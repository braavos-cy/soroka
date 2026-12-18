"""Tesseract wrappers (CLI): OSD, OCR with word boxes + searchable PDF in one call, Russian post-fixes."""
import csv
import io
import os
import re
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np

from ..config import settings

# Tesseract starts a thread per core unless told otherwise (OMP_NUM_THREADS is not enough): with a worker per core
# that is 40x slower (a page in 203 s instead of 5 s). Set in this process's environment, so that every Tesseract
# started from it has the limit, not only the calls made through _run (a helper, an eval or debug script).
os.environ.setdefault("OMP_THREAD_LIMIT", str(settings().tesseract_threads))
ENV = {**os.environ, "OMP_THREAD_LIMIT": str(settings().tesseract_threads)}
CYR = re.compile(r"[А-Яа-яЁё]")
LAT = re.compile(r"[A-Za-z]")
GRE = re.compile(r"[\u0386\u0388-\u03ce]")  # Greek letters, with and without accents

# Latin <-> Cyrillic look-alikes (§5.2)
LAT2CYR = str.maketrans("aeopcxyAEOPCXBKMHT", "аеорсхуАЕОРСХВКМНТ")
CYR2LAT = str.maketrans("аеорсхуАЕОРСХВКМНТ", "aeopcxyAEOPCXBKMHT")
LAT_LOOK = set("aeopcxyAEOPCXBKMHT")
CYR_LOOK = set("аеорсхуАЕОРСХВКМНТ")
_EDGE_PUNCT = ".,;:!?«»\"'()[]{}—–-…“”„"
# Latin and Cyrillic letters drawn exactly like Greek ones (a lone "о" in a Greek line is the article ο)
TO_GREEK = str.maketrans("AaBEeHIKMNOoPTXYZАВЕНКМОоРТХ", "ΑαΒΕεΗΙΚΜΝΟοΡΤΧΥΖΑΒΕΗΚΜΟοΡΤΧ")
GREEK_LINE = 0.8  # a line this Greek takes its look-alike words as Greek


def _run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, timeout=timeout, env=ENV)


def osd(img: np.ndarray) -> dict | None:
    """Tesseract OSD. Returns {rotate (clockwise deg to fix), orientation_conf, script, script_conf}."""
    small = img
    h, w = img.shape[:2]
    if max(h, w) > 2200:
        s = 2200 / max(h, w)
        small = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "in.png")
        cv2.imwrite(p, small)
        r = _run(["tesseract", p, "stdout", "--psm", "0", "-l", "osd"], timeout=120)
    out = r.stdout.decode(errors="replace")
    vals = dict(re.findall(r"^([A-Za-z ]+):\s*(.+)$", out, re.M))
    if "Rotate" not in vals:
        return None
    try:
        return {"rotate": int(vals["Rotate"]) % 360, "orientation_conf": float(vals.get("Orientation confidence", 0)),
                "script": vals.get("Script", "").strip(), "script_conf": float(vals.get("Script confidence", 0))}
    except ValueError:
        return None


def parse_tsv(tsv: str) -> list[dict]:
    rows = []
    for r in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        try:
            rows.append({k: (int(float(v)) if k not in ("text", "conf") else v) for k, v in r.items() if k})
        except (TypeError, ValueError):
            continue
    return rows


def ocr(image_path: str, langs: str, dpi: int, want_pdf: bool = True, psm: int = 3) -> dict:
    """One tesseract call -> TSV (words, boxes, confidences) and optionally the page's text layer: a 1-page PDF
    with the recognised text, invisible, where it is on the image, and not the image itself (it is kept once, as the
    page's render; pdfout puts the two together when a PDF is downloaded)."""
    with tempfile.TemporaryDirectory() as d:
        base = os.path.join(d, "out")
        args = ["tesseract", image_path, base, "-l", langs, "--psm", str(psm), "--dpi", str(dpi),
                "-c", "tessedit_create_tsv=1", "-c", "preserve_interword_spaces=1"]
        if want_pdf:
            args += ["-c", "tessedit_create_pdf=1", "-c", "textonly_pdf=1"]
        r = _run(args)
        if r.returncode != 0:
            raise RuntimeError("tesseract failed: " + r.stderr.decode(errors="replace")[-500:])
        tsv = Path(base + ".tsv").read_text(encoding="utf-8", errors="replace")
        pdf = Path(base + ".pdf").read_bytes() if want_pdf else None
    if pdf and "ell" in langs.split("+"):
        pdf = _greek_mu_in_pdf(pdf)
    rows = parse_tsv(tsv)
    words = []
    for r in rows:
        if r.get("level") != 5:
            continue
        t = (r.get("text") or "").strip()
        if not t:
            continue
        try:
            conf = float(r.get("conf", -1))
        except ValueError:
            conf = -1
        words.append({"text": fix_lookalikes(t), "raw": t, "conf": round(conf, 1),
                      "box": [r["left"], r["top"], r["width"], r["height"]],
                      "block": r["block_num"], "par": r["par_num"], "line": r["line_num"]})
    blocks = {}
    for r in rows:
        if r.get("level") == 2:
            blocks[r["block_num"]] = {"id": r["block_num"], "type": "text",
                                      "box": [r["left"], r["top"], r["width"], r["height"]]}
    return {"words": words, "blocks": list(blocks.values()), "pdf": pdf, **score_words(words)}


_PDF_HEX = re.compile(rb"<((?:[0-9A-F]{4})+)>")


def map_pdf_text(pdf: bytes, fn) -> bytes:
    """Tesseract's text-layer PDF with the text of each of its strings (a word and the space after it, drawn as 4-digit
    hex character codes) passed through `fn`; the PDF as it was when nothing changed."""
    import pikepdf

    def sub(mo: re.Match) -> bytes:
        try:
            old = bytes.fromhex(mo.group(1).decode()).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError):
            return mo.group(0)
        new = fn(old)
        return mo.group(0) if new == old else b"<" + new.encode("utf-16-be").hex().upper().encode() + b">"

    with pikepdf.open(io.BytesIO(pdf)) as doc:
        changed = False
        for page in doc.pages:
            page.contents_coalesce()  # one content stream, whether the page had one or several
            data = page.obj.Contents.read_bytes()
            new = _PDF_HEX.sub(sub, data)
            if new != data:
                page.obj.Contents.write(new)
                changed = True
        if not changed:
            return pdf
        out = io.BytesIO()
        doc.save(out)
        return out.getvalue()


def _pdf_hex(s: str) -> str:
    return s.encode("utf-16-be").hex().upper()


def _line_pdf_text(font: str, words: list[dict], page_h_pt: float, dpi: int) -> list[str]:
    """One line's invisible text (render mode 3), as Tesseract writes it: its glyph-less font (every code its Unicode
    value, every glyph half an em wide), each word stretched (Tz) over its box and set on the box's bottom, a space
    after each but the last so copied text has its spaces."""
    px = dpi / 72
    out = []
    for i, wd in enumerate(words):
        x, y, w, h = wd["box"]
        size = max(1.0, h / px)
        t = wd["text"] + (" " if i < len(words) - 1 else "")
        tz = 100 * (w / px) / max(0.01, len(t) * 0.5 * size)
        out += [f"/{font} {size:.2f} Tf", f"{tz:.2f} Tz",
                f"1 0 0 1 {x / px:.3f} {page_h_pt - (y + h) / px:.3f} Tm", f"[ <{_pdf_hex(t)}> ] TJ"]
    return out


def text_layer_from_words(pdf: bytes, words: list[dict], dpi: int) -> bytes:
    """Tesseract's text-layer PDF with its text written anew from `words` (the page's words, with their boxes):
    after lines were replaced (read again in another language, or by the handwriting reader). Tesseract writes a
    paragraph as one text object, so a line could not be taken out of it alone (taking out the object a replaced line
    started took the whole paragraph with it, and a line further down stayed twice). One text object per line. The PDF
    as it was when it has no glyph-less font to write with (a page Tesseract found no text on)."""
    import pikepdf

    with pikepdf.open(io.BytesIO(pdf)) as doc:
        page = doc.pages[0]
        res = page.obj.get("/Resources")
        fonts = res.get("/Font") if res is not None else None
        name = next((str(k)[1:] for k, f in (fonts.items() if fonts is not None else [])
                     if str(f.get("/BaseFont", "")) == "/GlyphLessFont"), None)
        if name is None:
            return pdf
        h_pt = float(page.mediabox[3])
        lines: dict = {}
        for wd in words:
            lines.setdefault((wd["block"], wd["par"], wd["line"]), []).append(wd)
        out = []
        for ws in lines.values():
            out += ["BT", "3 Tr", *_line_pdf_text(name, ws, h_pt, dpi), "ET"]
        page.contents_coalesce()
        page.obj.Contents.write(("\n".join(out) + "\n").encode())
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()


def _greek_mu_in_pdf(pdf: bytes) -> bytes:
    """The micro sign Tesseract's Greek model writes for mu, put right in the PDF's text layer too (see fix_lookalikes):
    in a word that also holds Greek letters."""
    return map_pdf_text(pdf, lambda t: t.replace("µ", "μ") if "µ" in t and GRE.search(t) else t)


# well-formed tokens that are not words: dates, times, phone numbers, e-mails, web addresses, amounts with a currency,
# numbers with a unit or an ordinal ending. Read wrongly (garbled or upside-down text) they lose their shape.
_UNITS = (r"г|гг|руб|р|коп|тыс|млн|млрд|шт|кг|гр|мг|т|км|м|см|мм|л|мл|га|кв|ч|мин|сек|с|"
          r"st|nd|rd|th|kg|g|mg|km|m|cm|mm|l|ml|pcs|h|min|sec|usd|eur|rub")
STRUCTURED = re.compile("|".join([
    r"\d{1,2}[./-]\d{1,2}[./-](?:\d{4}|\d{2})(?:г|г\.)?",          # 12.03.2026, 01/02/24, 12.03.2026г
    r"\d{4}-\d{1,2}-\d{1,2}",                                       # 2026-03-12
    r"\d{1,2}:\d{2}(?::\d{2})?",                                    # 10:30, 10:30:15
    r"\+\d{10,14}",                                                 # +79559656112
    r"\+?\d{0,3}\(?\d{2,5}\)?\d{0,4}(?:-\d{2,4}){1,3}",             # 965-61-12, (495)123-45-67, 8(999)123-45-67
    r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+",                                # e-mail
    r"(?:https?://|www\.)\S+",                                      # web address
    r"[\w-]+(?:\.[\w-]+)*\.(?:ru|com|org|net|рф|su|io|by|kz|ua|de|uk|info|biz)(?:/\S*)?",
    r"[$€₽£]\d[\d.,]*|\d[\d.,]*[$€₽£]",                             # $45.00, 45,00₽
    r"\d+(?:[.,]\d+)?(?:%|‰|°[CС]?)",                               # 15%, 36,6°C
    rf"\d+(?:[.,]\d+)?(?:{_UNITS})\.?",                             # 2026г., 5кг, 3pcs, 1st
    r"\d+-(?:й|я|е|го|му|ми|х|ое|ый|ий|ая|ые|ых)",                  # 2-й, 10-го
]), re.I)


def structured(core: str) -> bool:
    return bool(STRUCTURED.fullmatch(core))


def score_words(words: list[dict]) -> dict:
    confs = [w["conf"] for w in words if w["conf"] >= 0]
    mean_conf = float(np.mean(confs)) if confs else 0.0
    # share of the word-like tokens that read as real words. Plain numbers, prices and dot leaders ("321,00",
    # "........", a receipt is full of them) are left out: they are no sign of garbled text either way. Well-formed
    # dates, phone numbers, e-mails etc. count as read correctly (a page of only dates and phone numbers is not
    # garbled). Punctuation around a word («ПРОДУКТЫ», "покупку!") does not make it less of a word
    tokens, plausible = [], []
    for w in words:
        core = w["text"].strip(_EDGE_PUNCT)
        if len(core) >= 3 and structured(core):
            tokens.append(w)
            if w["conf"] >= 70:
                plausible.append(w)
            continue
        if len(core) < 3 or not any(c.isalpha() for c in core):
            continue
        tokens.append(w)
        if core.replace("-", "").isalpha() and w["conf"] >= 70 and not mixed_script(core):
            plausible.append(w)
    valid_ratio = len(plausible) / len(tokens) if tokens else 0.0
    return {"mean_conf": round(mean_conf, 1), "valid_ratio": round(valid_ratio, 3), "n_words": len(words),
            "real_words": real_words(words)}


VOWELS = set("aeiouyAEIOUYаеёиоуыэюяАЕЁИОУЫЭЮЯαεηιουωάέήίόύώϊϋΐΰΑΕΗΙΟΥΩΆΈΉΊΌΎΏΪΫ")
_SCRIPT_WORD = r"[A-Za-z]+|[А-Яа-яЁё]+|[\u0386\u0388-\u03ce]+"
WORDLIKE = re.compile(rf"^[^\w]*({_SCRIPT_WORD})(?:-({_SCRIPT_WORD}))?[^\w]*$")


def mixed_script(word: str) -> bool:
    """Letters of more than one script in one word: a misreading (Latin, Cyrillic and Greek look-alikes)."""
    return sum(bool(r.search(word)) for r in (CYR, LAT, GRE)) > 1


def real_words(words: list[dict], min_conf: float = 60) -> float:
    """How many OCR words look like real words: one script, >= 3 letters, a vowel, confident. Numbers with
    >= 3 digits count half. Texture/photo noise yields short, mixed, vowel-less or low-confidence tokens."""
    n = 0.0
    for w in words:
        t, conf = w["text"], w["conf"]
        if conf < min_conf:
            continue
        m = WORDLIKE.match(t)
        if m:
            core = m.group(1) + (m.group(2) or "")
            if len(core) >= 3 and any(c in VOWELS for c in core) and not mixed_script(core):
                n += 1
        elif sum(c.isdigit() for c in t) >= 3 and conf >= 70:
            n += 0.5
    return n


def greek_line(words: list[dict]) -> bool:
    return script_stats(" ".join(w["text"] for w in words))["gre"] >= GREEK_LINE


def greek_lookalikes(words: list[dict]) -> list[dict]:
    """In a line of Greek (GREEK_LINE of its letters), a word of only Latin or Cyrillic letters that look exactly like
    Greek ones is taken as Greek: Tesseract, choosing a language per word, cannot tell them apart. A line that is half
    English ("ΝΑΙ/ YES ΟΧΙ/ NO") is left alone."""
    if not greek_line(words):
        return words
    return [{**w, "text": greek_lookalike_word(w["text"])} for w in words]


def greek_lookalike_word(text: str) -> str:
    """A word of only Latin or Cyrillic letters drawn exactly like Greek ones, in Greek letters (see greek_lookalikes)."""
    letters = [c for c in text if c.isalpha()]
    if letters and not GRE.search(text) and all(c in "AaBEeHIKMNOoPTXYZАВЕНКМОоРТХ" for c in letters):
        return text.translate(TO_GREEK)
    return text


def fix_lookalikes(word: str) -> str:
    """Mixed-script word: convert look-alike letters to the word's dominant script (word-level context)."""
    if "µ" in word and GRE.search(word):  # Tesseract's Greek model writes the micro sign for mu (συµβαλλόμενοι)
        word = word.replace("µ", "μ")
    c, lat = len(CYR.findall(word)), len(LAT.findall(word))
    if not c or not lat:
        return word
    if c >= lat and all(ch in LAT_LOOK for ch in word if LAT.match(ch)):
        return word.translate(LAT2CYR)
    if lat > c and all(ch in CYR_LOOK for ch in word if CYR.match(ch)):
        return word.translate(CYR2LAT)
    return word


def script_stats(text: str) -> dict:
    c, lat, gr = len(CYR.findall(text)), len(LAT.findall(text)), len(GRE.findall(text))
    tot = c + lat + gr
    return {"cyr": c / tot if tot else 0.0, "lat": lat / tot if tot else 0.0, "gre": gr / tot if tot else 0.0,
            "letters": tot}


def detect_language(text: str) -> tuple[str, float]:
    """Script-based language ID: ru (Cyrillic), en (Latin), el (Greek), mixed (none of them dominant)."""
    s = script_stats(text)
    if s["letters"] < 20:
        return "", 0.0
    for lang, key in (("ru", "cyr"), ("en", "lat"), ("el", "gre")):
        if s[key] >= 0.6:
            return lang, s[key]
    return "mixed", max(s["cyr"], s["lat"], s["gre"])


def words_to_text(words: list[dict]) -> str:
    out, last = [], None
    for w in words:
        key = (w["block"], w["par"], w["line"])
        if last is not None:
            if key[:2] != last[:2]:
                out.append("\n\n")
            elif key != last:
                out.append("\n")
            else:
                out.append(" ")
        out.append(w["text"])
        last = key
    return "".join(out)


def quick_ocr_score(img: np.ndarray, langs: str, max_side: int = 1600) -> dict:
    """Cheap OCR used by the orientation fallback and consistency check.

    Tesseract's layout analysis also reads *sideways* text (it detects vertical lines and rotates them), so a page
    turned by 90 degrees can read as well as the upright one. Such words come back with boxes taller than wide:
    the score is multiplied by the share of words read horizontally. Small pages are upscaled (Tesseract wants
    an x-height of ~20 px), large ones downscaled."""
    h, w = img.shape[:2]
    s = min(2.0, max_side / max(h, w))
    small = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC) \
        if abs(s - 1) > 0.05 else img
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "q.png")
        cv2.imwrite(p, small)
        res = ocr(p, langs, 200, want_pdf=False, psm=3)
    # words of 3+ letters: a page of one short line ("АКТ № 5") has no longer ones to tell sideways reading by
    long_words = [x for x in res["words"] if len(x["text"].strip(_EDGE_PUNCT)) >= 3 and x["conf"] >= 50]
    vertical = sum(x["box"][3] > x["box"][2] for x in long_words) / len(long_words) if long_words else 0.0
    base = res["valid_ratio"] * 0.7 + res["mean_conf"] / 100 * 0.3
    return {"mean_conf": res["mean_conf"], "valid_ratio": res["valid_ratio"], "n_words": res["n_words"],
            "real_words": res["real_words"], "vertical": round(vertical, 2),
            "score": round(base * (1 - vertical), 3)}
