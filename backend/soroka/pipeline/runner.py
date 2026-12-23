"""Pipeline orchestration (§5.4). Jobs run in RQ workers.

process_document: split sources into pages (stage 0), run every page, finalize.
process_page:     run stages from `from_stage` on, keeping manual recipe values; render outputs.
finalize_document (control.py, re-exported here for queued jobs that name it so): aggregate text/tier,
                   acceptance outcome, search index. (Searchable PDFs are put together when downloaded: pdfout.py.)"""
import copy
import io
import json
import logging
import os
import re
import secrets
import socket
import struct
import tempfile
import traceback

import cv2
import numpy as np
import pypdfium2 as pdfium
from PIL import Image, UnidentifiedImageError
from sqlalchemy import text as sa_text

from .. import appsettings
from ..audit import audit
from .. import models as m
from ..config import settings
from ..db import SessionLocal
from ..formats import sniff
from ..jobs import enqueue_page, page_job_started
from ..search import documents_with_page
from ..storage import storage
from . import cv as C
from . import docclass as D
from . import docorient as R
from . import ocr as O
from . import cropvote as V
from . import pagemodel as PM
from .control import finalize_document, force_saved, halted, marked_non_document, worst
from .recipe import STAGES, add_version, lock_page, normalize, stage_index
from .sources import (ImageTooLarge, ImageUnreadable, OfficeConversionFailed, decode_image, decode_text, encode_image,
                      image_frame_count, office_to_pdf, pdf_page_images, pdf_page_kinds, pdf_page_words,
                      render_pdf_page, render_pdf_scan)

log = logging.getLogger("soroka.pipeline")
PHOTO_MIMES = {"image/jpeg", "image/heic", "image/webp", "image/avif"}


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


def failure_code(e: BaseException) -> str | None:
    """A failure a user can be told about in words, as the code the UI says it with (proc_<code>); None for the
    rest, which keep their technical text. The raw text ("image file is truncated (36 bytes not processed)",
    "Failed to load document (PDFium: Data format error)") was all a document showed."""
    if isinstance(e, (ImageTooLarge, Image.DecompressionBombError)):
        return "image_too_large"
    if isinstance(e, (ImageUnreadable, UnidentifiedImageError)):
        return "image_unreadable"
    if isinstance(e, pdfium.PdfiumError):
        return "pdf_unreadable"
    if isinstance(e, OfficeConversionFailed):
        return "office_unreadable"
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
            # TIFF for each page would be slow). One frame at a time: never all of them in memory together. Also kept:
            # a picture over MAX_PIXELS that cannot be decoded reduced (not a JPEG), so that every page job and
            # thumbnail does not decode it at full size again (~4 bytes a pixel: over a GB for a 100 MP PNG).
            for i in range(n):
                notes = []
                img = decode_image(data, i, notes)
                page_ids.append(_new_page(db, fo, i, "image", img, fo.mime in PHOTO_MIMES, written,
                                          store_original=n > 1 or "reduced" in notes).id)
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
        self.replaced = False  # replace_files was called: the run writes all four keys of the page
        self.files_at_start = {page.render_key, page.thumb_key, page.text_pdf_key, page.words_key} - {None}
        self.pending_candidates: dict[str, list[m.StageCandidate]] = {}

    def replace_files(self, page: m.Page) -> None:
        """The page's current output files are about to be replaced: delete them once this run is committed (or
        now, when this very run wrote them, e.g. the first OCR pass before a consistency re-run)."""
        self.replaced = True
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


def load_original(page: m.Page, notes: list | None = None) -> np.ndarray:
    """The page as it came in. Scanned PDF pages have no stored original: they are drawn from the PDF each time
    (the same pixels every time, in about half a second). Stored as a lossless PNG, one was ~4 MB, ten times the
    PDF page it came from. A single picture (a photo, a PNG) is decoded from the file as received, likewise. Only
    frames of multi-page TIFFs, pictures too large to decode reduced and pages from older versions have a stored
    copy (original_key). `notes`: see decode_image."""
    if page.original_key is None and (page.file.mime or "").startswith("image/"):
        # a single picture: decoded from the file as received, the same way it was split (EXIF turn, size limit)
        img = decode_image(storage().get(page.file.blob_key), page.source_index, notes)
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
            current, *files = db.execute(sa_text(
                "SELECT current_recipe_id, render_key, thumb_key, text_pdf_key, words_key FROM page WHERE id = :i "
                "FOR UPDATE"), {"i": page.id}).one()
        if current != run.recipe_id:
            raise _Superseded()
        if run.replaced:
            # files another run of this page committed while this one worked (a second job of the same recipe):
            # replaced by this run's, they are garbage too (garbage was taken from the page as this run loaded it)
            run.garbage += [k for k in files if k and k not in run.files_at_start and k not in run.written]
        run.write_candidates()
        page.stages = run.stages
        if json.dumps(run.recipe, sort_keys=True) != run.old_recipe:
            _store_recipe(db, page, run)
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
        page_id = page.id
        lock_page(db, page_id)  # like a commit of a result: one committed meanwhile is seen
        page = db.get(m.Page, page_id, populate_existing=True)
        if page is None:  # deleted meanwhile (its document was purged)
            return
        if run is not None and (page.current_recipe_id != run.recipe_id or (
                {page.render_key, page.thumb_key, page.text_pdf_key, page.words_key} - {None}) != run.files_at_start):
            # a newer edit is being rendered, or another run of this page committed its result meanwhile: the
            # failure of this older run must not mark that page failed
            db.rollback()
            log.info("page %s: this run failed, but the page has moved on; its state is kept", page_id)
            return
        page.status, page.tier = "error", "low"
        page.error = failure_code(e) or f"{e}\n{traceback.format_exc()[-1500:]}"
        db.commit()


def _store_recipe(db, page: m.Page, run: PageRun) -> None:
    """The run's recipe, changed by what it estimated: a new "auto" version after the one it ran from. Not when it
    re-rendered a version in the middle of the history (undo / redo, rendered from OCR on): that version is updated
    in place. A new version there went to the end of the history, after the very edit being undone, and the next
    undo stepped back onto that edit (rotate, undo: still turned; every undo added one more version). What such a
    render changes is derived from the version itself (the mesh and the turn it was drawn for), nothing estimated."""
    latest = db.query(m.Recipe.id).filter_by(page_id=page.id).order_by(m.Recipe.version.desc()).limit(1).scalar()
    if run.from_idx >= stage_index("ocr") and latest != run.recipe_id:
        db.get(m.Recipe, run.recipe_id).data = copy.deepcopy(run.recipe)  # a new object: JSON is saved when replaced
        return
    add_version(db, page, run.recipe, note="auto")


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
    else:  # nothing was recognised: the text came from the file, and there are no pictures or they are read already
        run.record("ocr", "skipped", None, "pdf_text_layer", reason="text_from_file", words=len(words), images=0,
                   images_read_already=info["images_read_already"])
    run.record("layout", "skipped", None, reason="phase2")
    run.record("consistency", "skipped", None)
    lang, _ = O.detect_language(text)
    # no PDF of its own: its PDF page is copied from the source when a PDF is downloaded (keeps the vector text)
    _store_outputs(run, page, img, None, {"words": words, "blocks": [], "width": img.shape[1],
                                          "height": img.shape[0]}, text, lang, ".jpg")
    run.record("outputs", "done", "high")


def _ocr_page_images(pdf: bytes, index: int, dpi: int, langs: str) -> tuple[str, list[dict], dict]:
    """OCR of the pictures on a born-digital page: (their text, their words with boxes in page pixels at `dpi`,
    info). A picture whose OCR finds no real words (a photo, a chart, a logo) adds nothing; one the page's text
    layer has read already (a scan with its OCR layer) is not read again."""
    texts, words, used, confs, turned = [], [], 0, [], 0
    images, covered = pdf_page_images(pdf, index, dpi)
    for i, (img, (x0, y0, x1, y1), page_turn) in enumerate(images):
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
        # on the drawn page the picture is turned with the page (/Rotate): a box on the picture as stored is a box
        # on that turned picture (seen from it, the stored one is turned back the rest of the way)
        tw, th = (h, w) if page_turn in (90, 270) else (w, h)
        fx, fy = (x1 - x0) / tw, (y1 - y0) / th  # turned picture pixels -> page pixels
        for x in res["words"]:
            bx, by, bw, bh = _unrotate_box(_unrotate_box(x["box"], angle, w, h), (360 - page_turn) % 360, tw, th)
            words.append({**x, "block": 1000 * (i + 1) + x["block"],  # apart from the text layer's lines
                          "box": [int(x0 + bx * fx), int(y0 + by * fy), int(bw * fx), int(bh * fy)]})
            if x["conf"] >= 0:
                confs.append(x["conf"])
        texts.append(O.words_to_text(res["words"]))
    mean_conf = round(sum(confs) / len(confs), 1) if confs else 0.0
    return "\n\n".join(texts), words, {"images": len(images), "images_with_text": used, "images_turned": turned,
                                        "images_read_already": covered, "n_words": len(words),
                                        "mean_conf": mean_conf}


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
    notes = []
    orig = load_original(page, notes)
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
        if "truncated" in notes:  # only the part of the file that came: to be looked at
            q["flags"].append("truncated")
            q["tier"] = "low"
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
        if V.available():
            return _voted_crop(run, orig, cands, chosen, sig)
        # without the page corner model: the edge detectors' best quad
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


CURVED_VOTES = 3  # MobileSAM answers (of 4) that must agree on the outline before a page is cropped along its bent edges


def _voted_crop(run: PageRun, orig: np.ndarray, cands: list[C.Candidate], detected: C.Candidate, sig: dict) -> float:
    """The crop the page models agree on (cropvote): sure -> OK, else "needs review" with the reason (`reason`:
    few_agree, half_page, no_page_found) and the most likely crop in place. The other answers and the edge detectors'
    quads (`cands`, `detected` their best) are options in the editor. A photographed page with bent edges (a bound
    book) is cropped along its outline and flattened. Returns the boundary score."""
    crop = run.recipe["crop"]
    is_scan = _is_scan(detected, sig)
    page = V.find_page(orig, scan=is_scan)
    votes = {k: page[k] for k in ("agree", "found", "half", "votes")}
    page_mask = {"reason": "scan"} if is_scan else {}
    if page["quad"] is None:
        # nothing to go by (an empty picture): the detectors' best quad, to be looked at
        method, quad, reason = detected.method, detected.value["quad"], "no_page_found"
        crop.update({"quad": quad, "method": method, "mode": "quad", "polygon": None})
    else:
        method, quad = "model_vote", page["quad"]
        reason = None if page["sure"] else ("few_agree" if page["agree"] < V.NEED else "half_page")
        crop.update({"quad": quad, "method": method, "mode": "quad", "polygon": page["outline"]})
        if page["outline"]:
            page_mask.update({"bend": round(PM.outline_bend(page["outline"]), 4), "area": page["area"], "votes": page["outline_votes"]})
            if not is_scan and page["outline_votes"] >= CURVED_VOTES and V.bent(page["outline"], page["area"]):
                corners = PM.mask_corners(np.array(page["outline"], np.float32))
                method, quad = "page_mask", corners.round(1).tolist()
                crop.update({"mode": "mask", "quad": quad})
    total = max(1, page["found"])
    score = round(page["agree"] / total, 3)
    voted = [C.Candidate("model_vote", {"quad": quad}, score, {"agree": page["agree"]})] if page["quad"] else []
    voted += [C.Candidate("model_vote", {"quad": q}, round(n / total, 3), {"agree": n}) for n, q in page["others"]]
    options = voted + cands
    run.candidates("crop", options, voted[0] if voted else detected)
    run.set_auto_value("crop", crop["polygon"] if crop["mode"] == "mask" else quad)
    run.record("crop", "done", "low" if reason else "high", method, score=score, **({"reason": reason} if reason else {}),
               **votes, flat_scan=sig["flat_scan"], page_mask=page_mask,
               candidates=[{"method": c.method, "score": c.score, "quad": c.value["quad"]} for c in options])
    return score


def _is_scan(chosen: C.Candidate, sig: dict) -> bool:
    return chosen.method in ("full_frame", "blank_border") and sig.get("flat_scan", 0.0) > 0.7


def _outline_crop(crop: dict, orig: np.ndarray, chosen: C.Candidate, sig: dict) -> tuple[str, dict]:
    """Photos: the page outline from MobileSAM (follows curved and partly covered pages; editable). Curved pages
    (bound books, curls) are cropped along it and flattened; flat pages and scans keep the exact 4-corner crop
    (their outline is straight or the whole image), the outline is kept for the editor. Not on scans (the page is
    the whole frame): there MobileSAM outlines the text area instead of the page. Updates `crop`; returns the crop
    method and what the outline step found."""
    method = chosen.method
    polygon, page_mask = (None, {"reason": "scan"}) if _is_scan(chosen, sig) else PM.page_outline(orig)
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
    # a scan left as it is: the page is flat. The curvature is still noted, but not judged: handwriting across a
    # form's dotted lines measured as curved text lines, and the step said "try turning flattening on"
    scan = ((run.stages.get("crop", {}).get("info") or {}).get("page_mask") or {}).get("reason") == "scan"
    if scan and not on:
        tier = "high"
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


def _cleanup_stage(run: PageRun, img: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """8. cleanup: the page in its colour mode with the background evened out, as shown and as read (see
    _cleaned)."""
    cl = run.recipe["cleanup"]
    if run.auto("cleanup"):
        mode, info = C.choose_cleanup_mode(C.whiten(C.downscale(img, 1200)[0], fill=False))
        cl.update({"mode": mode, "strength": 1.0})
        run.set_auto_value("cleanup", mode)
        run.record("cleanup", "done", "high", "background_division", mode=mode, **info)
    else:
        _manual(run, "cleanup", mode=cl["mode"])
    return _cleaned(img, cl)


def _cleaned(img: np.ndarray, cl: dict) -> tuple[np.ndarray, np.ndarray]:
    """The cleaned page as shown (photos, stamps and coloured areas keep their colour) and as OCR reads it (those
    areas whitened away: it read a little more that way); see C.cleanup_pair. Often the same image."""
    return C.cleanup_pair(img, cl["mode"] or "gray", float(cl["strength"]))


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
    return C.gray(C.whiten(small, fill=False))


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
    if o and o.get("script") == "Greek" and o.get("script_conf", 0) > 1:
        return "ell+eng"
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


EXACT_LANGS = {"ru": "rus", "en": "eng", "el": "ell"}  # page language -> its own Tesseract model
GREEK_SCRIPT_CONF = 1.0  # OSD's script confidence: a Greek page measured 2.0, Russian 4.0 (Cyrillic), English 19 (Latin)


def read_page(path: str, clean: np.ndarray, langs: str, dpi: int, auto: bool) -> tuple[dict, str, str, list, dict | None]:
    """OCR of the page image at `path` (`clean` in memory), in the languages set; when they were not set by hand
    (`auto`), a doubtful page is read again in its own language (pass 2) and its weak lines in every language.
    Returns (the reading, its text, its language, the passes, the block re-reading info)."""
    res = O.ocr(path, langs, dpi)
    text = O.words_to_text(res["words"])
    lang, conf = O.detect_language(text)
    passes = [{"langs": langs, "mean_conf": res["mean_conf"], "valid_ratio": res["valid_ratio"]}]
    kept = langs  # the languages of the reading kept
    # pass 2 (expensive on doubt): exact language model when language is confident and quality is doubtful;
    # a page that is not clearly Russian may be Greek, which the Russian and English models read as garbage
    # (ΣΥΜΒΟΛΑΙΟ -> 2YMBOAAIO): Tesseract's script detection tells, and the page is read in Greek
    if auto and res["mean_conf"] < 80:
        exact = EXACT_LANGS.get(lang) if conf >= 0.9 else None
        if exact is None or (lang == "en" and "ell" not in langs.split("+")):
            o = O.osd(clean)
            if o and o["script"] == "Greek" and o["script_conf"] >= GREEK_SCRIPT_CONF:
                exact = "ell+eng"
        if exact and exact != langs:
            res2 = O.ocr(path, exact, dpi)
            passes.append({"langs": exact, "mean_conf": res2["mean_conf"], "valid_ratio": res2["valid_ratio"]})
            if res2["valid_ratio"] + res2["mean_conf"] / 200 > res["valid_ratio"] + res["mean_conf"] / 200:
                res, kept = res2, exact
                text = O.words_to_text(res["words"])
                lang, conf = O.detect_language(text)
    reread = None
    if auto:
        res, reread = _reread_weak_lines(clean, res, kept, dpi, os.path.dirname(path))
        if reread.get("replaced"):
            text = O.words_to_text(res["words"])
            lang, conf = O.detect_language(text)
    return res, text, lang, passes, reread


def _ocr_and_outputs(db, page: m.Page, run: PageRun, cleaned: tuple[np.ndarray, np.ndarray]) -> dict:
    """OCR, layout and the page's outputs. cleaned: the page as shown (stored, and the picture of the PDF) and as
    OCR reads it (the same size; see _cleaned)."""
    rec = run.recipe
    bw = rec["cleanup"]["mode"] == "bw"
    clean = _capped(cleaned[0], bw)
    read = clean if cleaned[1] is cleaned[0] else _capped(cleaned[1], bw)
    h, w = clean.shape[:2]
    dpi = int(max(150, min(600, w / 8.27)))  # assume an A4-ish page width for the PDF page size
    ext = ".png" if bw else ".jpg"
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "page" + ext)
        _write_page_image(path, clean, dpi)
        read_path = path
        if read is not clean:
            read_path = os.path.join(d, "read" + ext)
            _write_page_image(read_path, read, dpi)
        res, text, lang, passes, reread = read_page(read_path, read, rec["ocr"]["langs"], dpi, run.auto("ocr"))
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
               n_words=res["n_words"], language=lang, passes=passes, doc_sure=doc_sure,
               **({"lines_reread": reread} if reread else {}))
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


REREAD_MIN_LETTERS = 8  # letters a line needs to be worth reading again (not a stamp's scribble, not "А.А.")
REREAD_MAX_LINES = 40  # the longest weak lines only: a page of noise must not be probed without end
REREAD_MAX_FULL = 12  # lines read again in full, one Tesseract run each
REREAD_BATCH = 12  # lines probed in one Tesseract run
REREAD_PAD = 8  # page pixels around a line's box sideways (its letters can reach past it); up and down: a fifth of it
REREAD_BORDER = 24  # white margin around a cut-out line (Tesseract reads text with no margin badly)
REREAD_GAP = 40  # white space between the lines stacked into one image for the probe
# Measured on 250 production pages (Russian and English, two pages of a Greek/English form): read again in every
# language, Russian text that reads badly (a poor scan, a stamp, handwriting) often scores as well as before, with
# Greek-looking gibberish in it (сотрудничество -> сотрууфичество ΤΟΤΟΝΗΤΟΠΗΜΗ), and Russian initials turn Greek
# (А.А. -> Α.Α.: they look the same and are no longer found). Probed in Greek and English, the form's Greek text read
# with confidence 83-93, 60-88% real words and 39-88% of its letters Greek; the best Russian candidate (a bank stamp)
# with 50 and 33%, the rest lower. A line is read in full only when the probe reads that well, and taken only when
# the full reading does too.
# Greek read as Russian and English comes out partly in Latin letters (Greek capitals look Latin: ΓΝΩΡΙΖΩ ΕΠΙΣΗΣ ->
# TNQPIZQ EMIZHE; small letters rather look Cyrillic: μίσθωσης κατοικίας -> н(обыстпс катоик(ас): the form's Greek text
# had 63-96% Latin letters, a block of small Greek letters 24% (a line of them alone 11%), most Russian text less.
# Only lines with this much Latin, in themselves or in their block, are probed for Greek.
GREEK_PROBE_MIN_LATIN = 0.15
PROBE_MIN = {"share": 0.35, "valid_ratio": 0.5, "mean_conf": 75}
TAKE_MIN = {"share": 0.35, "valid_ratio": 0.5, "mean_conf": 75}
SCRIPT_LANGS = ("rus", "ell", "eng")  # the models there are, each the language of one script


def _line_quality(sc: dict) -> float:
    return sc["valid_ratio"] + sc["mean_conf"] / 200


def _new_script_share(words: list[dict], langs: list[str]) -> float:
    """The share of the words' letters in the scripts of `langs`."""
    s = O.script_stats(O.words_to_text(words))
    return sum(s[{"rus": "cyr", "ell": "gre", "eng": "lat"}[x]] for x in langs)


def _reads_well(words: list[dict], langs: list[str], need: dict) -> bool:
    sc = O.score_words(words)
    return (sc["valid_ratio"] >= need["valid_ratio"] and sc["mean_conf"] >= need["mean_conf"]
            and _new_script_share(words, langs) >= need["share"])


def _reread_weak_lines(img: np.ndarray, res: dict, langs: str, dpi: int, workdir: str) -> tuple[dict, dict]:
    """A page in two or three languages (a Russian letter with a Greek stamp, a Greek form with English lines and
    handwriting): the page is read in the languages it was set to, so text in another one comes out as garbage (Greek
    read as Russian: ΣΥΜΒΟΛΑΙΟ -> 2YMBOAAIO). Each line that reads badly is probed in the languages the page was not
    read in (and English), all of them in one Tesseract run (stacked into one image); a line that reads well that way
    is read again on its own in every language, and taken when it reads well in the new script. A line taken replaces
    the old one in place: its words in the page's words, its text in the PDF's text layer.
    Returns (the reading, info for the stage record)."""
    missing = [x for x in SCRIPT_LANGS if x not in langs.split("+")]
    if not missing:
        return res, {}
    lines: dict = {}
    blocks: dict = {}
    for wd in res["words"]:
        lines.setdefault((wd["block"], wd["par"], wd["line"]), []).append(wd)
        blocks.setdefault(wd["block"], []).append(wd)
    block_latin = {k: O.script_stats(O.words_to_text(ws))["lat"] for k, ws in blocks.items()}
    weak = []
    for key, ws in lines.items():
        letters = sum(c.isalpha() for x in ws for c in x["text"])
        if letters < REREAD_MIN_LETTERS:
            continue
        if missing == ["ell"] and max(O.script_stats(O.words_to_text(ws))["lat"],
                                      block_latin[key[0]]) < GREEK_PROBE_MIN_LATIN:
            continue
        sc = O.score_words(ws)
        if sc["valid_ratio"] < 0.6 or sc["mean_conf"] < 70:
            weak.append((letters, key, sc))
    weak = sorted(weak, key=lambda t: -t[0])[:REREAD_MAX_LINES]
    if not weak:
        return res, {}
    h, w = img.shape[:2]
    gray = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    tight = {key: _line_box(ws) for key, ws in lines.items()}
    crops = []  # (key, old score, page box x0, y0, x1, y1, the line's own box)
    for _, key, sc in weak:
        lx0, ly0, lx1, ly1 = tight[key]
        dy = max(4, (ly1 - ly0) // 5)
        y0, y1 = max(0, ly0 - dy), min(h, ly1 + dy)
        # the margin stops short of the lines above and below (cut with the line, they were read twice)
        for other, (ox0, oy0, ox1, oy1) in tight.items():
            if other == key or ox1 < lx0 or ox0 > lx1:
                continue
            if oy1 <= ly0 + (ly1 - ly0) // 3:
                y0 = max(y0, min(oy1 + 1, ly0))
            elif oy0 >= ly1 - (ly1 - ly0) // 3:
                y1 = min(y1, max(oy0 - 1, ly1))
        crops.append((key, sc, max(0, lx0 - REREAD_PAD), y0, min(w, lx1 + REREAD_PAD), y1, tight[key]))
    # the probe, in batches of the longest lines first: a batch in which no line reads as the new script ends it (a
    # page of handwriting or noise has dozens of weak lines, none of them Greek: reading them all took up to 34 s)
    probe_langs = "+".join(missing + ([] if "eng" in missing else ["eng"]))
    on_line: list[list[dict]] = [[] for _ in crops]
    probed = 0
    for start in range(0, len(crops), REREAD_BATCH):
        batch = range(start, min(start + REREAD_BATCH, len(crops)))
        probed += len(batch)
        _probe_lines(gray, [crops[i] for i in batch], probe_langs, dpi, workdir, [on_line[i] for i in batch])
        if not any(on_line[i] and _reads_well(on_line[i], missing, PROBE_MIN) for i in batch):
            break
    full_langs = "+".join(x for x in SCRIPT_LANGS if x in langs.split("+") or x in missing)
    taken, read_again, b = [], 0, REREAD_BORDER
    for i, (key, sc, x0, y0, x1, y1, box) in enumerate(crops):
        if read_again >= REREAD_MAX_FULL or not on_line[i] or not _reads_well(on_line[i], missing, PROBE_MIN):
            continue
        read_again += 1
        crop = cv2.copyMakeBorder(img[y0:y1, x0:x1], b, b, b, b, cv2.BORDER_CONSTANT,
                                  value=(255,) * (1 if img.ndim == 2 else 3))
        p = os.path.join(workdir, f"line{i}.png")
        cv2.imwrite(p, crop)
        r = _on_line(O.ocr(p, full_langs, dpi, psm=6), box[1] - y0 + b, box[3] - y0 + b, dpi)
        if r["words"] and _reads_well(r["words"], missing, TAKE_MIN) and _line_quality(r) > _line_quality(sc):
            taken.append((key, x0, y0, x1, y1, r, box))
    info = {"probed": probed, "read_again": read_again, "replaced": len(taken)}
    if not taken:
        return res, info
    return _splice_lines(res, taken, h, dpi), info


def _probe_lines(gray: np.ndarray, crops: list, langs: str, dpi: int, workdir: str, found: list[list[dict]]) -> None:
    """The lines read in one Tesseract run, stacked one above the other in one image: each word read goes into `found`
    for the line it lies on."""
    b = REREAD_BORDER
    stack = np.full((sum(c[5] - c[3] + REREAD_GAP for c in crops) + 2 * b,
                     max(c[4] - c[2] for c in crops) + 2 * b), 255, np.uint8)
    spans, y = [], b
    for *_, x0, y0, x1, y1, _box in crops:
        stack[y:y + y1 - y0, b:b + x1 - x0] = gray[y0:y1, x0:x1]
        spans.append((y, y + y1 - y0))
        y += y1 - y0 + REREAD_GAP
    sp = os.path.join(workdir, "lines.png")
    cv2.imwrite(sp, stack)
    for wd in O.ocr(sp, langs, dpi, want_pdf=False, psm=6)["words"]:
        cy = wd["box"][1] + wd["box"][3] / 2
        i = next((i for i, (a, z) in enumerate(spans) if a - REREAD_GAP / 2 <= cy < z + REREAD_GAP / 2), None)
        if i is not None:
            found[i].append(wd)


def _line_box(words: list[dict]) -> tuple[int, int, int, int]:
    """The box of a line's words. Its height from the words of ordinary height: a scribble Tesseract counts as a word
    of the line (one 4 times as tall, on a form) would stretch it over the line below."""
    hs = sorted(x["box"][3] for x in words)
    usual = [x for x in words if x["box"][3] <= 1.8 * hs[len(hs) // 2]] or words
    return (min(x["box"][0] for x in words), min(x["box"][1] for x in usual),
            max(x["box"][0] + x["box"][2] for x in words), max(x["box"][1] + x["box"][3] for x in usual))


def _on_line(r: dict, top: int, bottom: int, dpi: int) -> dict:
    """A cut-out line's reading with only what lies on the line itself, between `top` and `bottom` (pixels of the
    cut-out): a bit of the line above or below, read as a line of its own, is dropped from its words and its PDF."""
    def on(y: float) -> bool:
        return top <= y <= bottom

    words = [x for x in r["words"] if on(x["box"][1] + x["box"][3] / 2)]
    if len(words) == len(r["words"]):
        return r
    pdf = _drop_pdf_lines(r["pdf"], lambda x, y: not on(y), dpi) if r["pdf"] else None
    return {**r, "words": words, "pdf": pdf, **O.score_words(words)}


def _drop_pdf_lines(pdf: bytes, drop, dpi: int) -> bytes:
    """Tesseract's text-layer PDF without the lines `drop(x, y)` says (x, y: where the line's text starts, in pixels of
    the image it was read from). Each line is its own BT … ET text object, placed by its Tm."""
    import pikepdf

    px = dpi / 72
    with pikepdf.open(io.BytesIO(pdf)) as doc:
        page = doc.pages[0]
        page.contents_coalesce()
        top = float(page.mediabox[3])

        def sub(mo: re.Match) -> bytes:
            pos = re.search(rb"(-?[\d.]+)\s+(-?[\d.]+)\s+Tm", mo.group(0))
            if pos and drop(float(pos.group(1)) * px, (top - float(pos.group(2))) * px):
                return b""
            return mo.group(0)

        page.obj.Contents.write(re.sub(rb"BT\b.*?\bET\b\s*", sub, page.obj.Contents.read_bytes(), flags=re.S))
        out = io.BytesIO()
        doc.save(out)
        return out.getvalue()


def _splice_lines(res: dict, taken: list, page_h: int, dpi: int) -> dict:
    """The page's reading with the lines read again put in place of the old ones: their words moved to page
    coordinates (in the old line's block, paragraph and line), and the PDF's text layer written anew from the words."""
    b = REREAD_BORDER
    new_words = {key: O.greek_lookalikes([{**wd, "block": key[0], "par": key[1], "line": key[2],
                                           "box": [wd["box"][0] + x0 - b, wd["box"][1] + y0 - b, wd["box"][2], wd["box"][3]]}
                                          for wd in r["words"]])
                 for key, x0, y0, x1, y1, r, _box in taken}
    words, done = [], set()
    for wd in res["words"]:
        key = (wd["block"], wd["par"], wd["line"])
        if key in new_words:
            if key not in done:
                words += new_words[key]
                done.add(key)
            continue
        words.append(wd)
    # the text layer written anew from the words: Tesseract writes a paragraph as one text object, so taking out the
    # object a replaced line started took the whole paragraph with it (and a line further down stayed twice)
    pdf = O.text_layer_from_words(res["pdf"], words, dpi) if res["pdf"] else None
    return {"words": words, "blocks": res["blocks"], "pdf": pdf, **O.score_words(words)}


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
                    audit(db, None, "malware_scan_skipped", doc.id, file=fo.filename, size=fo.size,
                          result=str(e)[:200])
                    db.commit()
                    hit = None
                if hit:
                    doc.status, doc.status_detail = "infected", hit
                    audit(db, None, "malware_detected", doc.id, result=hit)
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
                # a long document should not hold up live ingest: beyond the first pages it waits behind pages
                # just received (high), but not behind the bulk backlog (low), where the rest of a 6-page letter
                # waited as long as an import of thousands of pages took. A bulk document stays in the backlog.
                prio = doc.queue if i < 4 or doc.queue == "low" else "default"
                enqueue_page(p.id, "quality", prio)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            log.exception("document %s failed", document_id)
            doc = db.get(m.Document, document_id)
            doc.status, doc.status_detail = "error", (failure_code(e) or str(e))[:2000]
            db.commit()
            return
        if todo:
            return
    finally:
        db.close()
    finalize_document(document_id)


def process_page_job(page_id: int, from_stage: str) -> None:
    """Whether the page was force-saved is read from its documents (force_saved), not passed with the job."""
    page_job_started(page_id)  # before the page is read (see enqueue_page)
    db = SessionLocal()
    try:
        p = db.get(m.Page, page_id)
        if p is None:
            return
        docs = documents_with_page(db, page_id)
        if docs and all(halted(d) for d in docs):  # trashed / rejected meanwhile: resume will pick it up
            if p.status != "ready":
                p.status = "stopped"
                db.commit()
            return
        if marked_non_document(db, p):  # the user said: not a document -> do not process it
            if p.status != "ready":
                p.status = "excluded"
                db.commit()
        else:
            process_page(db, p, from_stage, any(force_saved(d) for d in docs))
        doc_ids = [d.id for d in docs]
    finally:
        db.close()
    for d in doc_ids:
        finalize_document(d)
