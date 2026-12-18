"""Stage 0: decode and normalize sources into pages (images, PDF pages, office via LibreOffice)."""
import ctypes
import io
import os
import re
import subprocess
import tempfile
import threading

import cv2
import numpy as np
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, ImageFile, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover
    pass

MAX_PIXELS = 60_000_000
Image.MAX_IMAGE_PIXELS = 200_000_000
# Larger pictures that only decode at full size (PNG, TIFF, HEIC, WebP: only a JPEG can be decoded reduced) are
# refused. Decoding one takes ~4 bytes per pixel before it can be reduced: a 144 MP PNG of 450 KB took 1.7 GB, and a
# 400 MP one (still let through by Pillow's bomb check) more than the worker's 3 GB, killing whatever job held it.
MAX_DECODE_PIXELS = 120_000_000


class ImageTooLarge(ValueError):
    """A picture too large to decode (MAX_DECODE_PIXELS, or Pillow's decompression bomb limit)."""


class ImageUnreadable(ValueError):
    """A picture with nothing in it that decodes (not an image, or cut off before its first rows)."""


class OfficeConversionFailed(RuntimeError):
    """LibreOffice could not turn the file into a PDF (a damaged or password-protected office file)."""


MAX_FRAMES = 1000  # pages taken from one multi-page image (a TIFF): the rest are left out


def _open(data: bytes) -> Image.Image:
    try:
        return Image.open(io.BytesIO(data))
    except Image.DecompressionBombError as e:
        raise ImageTooLarge(str(e)) from None


def image_frame_count(data: bytes) -> int:
    """Pages of an image file: frames of a multi-page TIFF (at most MAX_FRAMES), 1 for anything else (a GIF's
    animation frames are not pages). Read from the headers, nothing is decoded."""
    im = _open(data)
    if (im.format or "").upper() == "GIF":
        return 1
    return max(1, min(MAX_FRAMES, getattr(im, "n_frames", 1)))


_TRUNCATED = threading.Lock()  # Pillow's switch for cut-off files is global: one decode at a time turns it on


def _load(data: bytes, index: int, truncated_ok: bool) -> tuple[Image.Image, bool]:
    """The frame decoded, reduced while decoding when the format allows it; and whether it had to be decoded at
    full size although it is larger than MAX_PIXELS."""
    im = _open(data)
    if index:
        im.seek(index)
    px = im.width * im.height
    if px > MAX_PIXELS:
        if (im.format or "").upper() == "JPEG":
            im.draft("RGB", (im.width // 2, im.height // 2))  # decoded at a fraction of its size (1/2, 1/4, 1/8)
        elif px > MAX_DECODE_PIXELS:
            raise ImageTooLarge(f"{im.width}x{im.height} {im.format}")
    if truncated_ok:
        with _TRUNCATED:
            ImageFile.LOAD_TRUNCATED_IMAGES = True
            try:
                im.load()
            finally:
                ImageFile.LOAD_TRUNCATED_IMAGES = False
    else:
        im.load()
    if px > MAX_PIXELS and (im.format or "").upper() != "JPEG":
        f = int((px / MAX_PIXELS) ** 0.5)  # whole-number reduction; the exact fit comes in decode_image
        if f >= 2:
            im = im.reduce(f)  # the full-size picture is let go here
        return im, True
    return im, False


CUT_OFF_ROWS = 16  # the band being decoded when the data ran out (a JPEG's row of 8x8 / 16x16 blocks): partly junk


def _cut_off_part(im: Image.Image) -> Image.Image | None:
    """A cut-off file decoded as far as it goes: the rows it did not reach (all one colour: the decoder's filling)
    dropped, and the last band before them. None when (next to) nothing was reached."""
    a = np.asarray(im)
    rows = a.reshape(a.shape[0], -1)
    filled = (rows == rows[-1:, :1]).all(axis=1)  # rows entirely the colour of the last pixel
    reached = np.flatnonzero(~filled)
    end = int(reached[-1]) + 1 - CUT_OFF_ROWS if len(reached) else 0
    if end < 2 * CUT_OFF_ROWS:
        return None
    return im.crop((0, 0, im.width, end))


def decode_image(data: bytes, index: int = 0, notes: list | None = None) -> np.ndarray:
    """One page of an image file, EXIF orientation applied (and thus stripped), at most MAX_PIXELS. Only that frame
    is decoded, and a very large picture is decoded reduced: all frames of a TIFF used to be held at full size at
    once (a small file with many large frames took more memory than the worker has). A picture too large to decode
    in memory raises ImageTooLarge. A cut-off file (a photo whose transfer broke off) gives the part that is there
    and adds "truncated" to `notes`: it failed the whole document, with nothing to show. "reduced" in `notes`: the
    picture was decoded at full size to be made smaller (worth keeping the smaller copy: see runner._split)."""
    try:
        im, reduced = _load(data, index, False)
    except OSError as e:
        if "truncated" not in str(e):
            raise
        im, reduced = _load(data, index, True)
        im = _cut_off_part(im)
        if im is None:
            raise ImageUnreadable("nothing decodes before the file is cut off") from None
        if notes is not None:
            notes.append("truncated")
    if reduced and notes is not None:
        notes.append("reduced")
    try:
        ImageOps.exif_transpose(im, in_place=True)  # EXIF orientation dropped (no copy when there is none)
    except Exception:  # noqa: BLE001 - broken EXIF must not block ingest
        pass
    # the size cap before any change of colour mode (a grey or palette picture is 1 byte a pixel, RGB 4 in Pillow)
    if im.mode in ("1", "P"):  # resized only by picking pixels: made smooth first
        im = im.convert("RGBA" if im.mode == "P" else "L")
    if im.width * im.height > MAX_PIXELS:
        s = (MAX_PIXELS / (im.width * im.height)) ** 0.5
        im = im.resize((int(im.width * s), int(im.height * s)), Image.LANCZOS)
    if im.mode in ("RGBA", "LA", "PA"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    elif im.mode != "RGB":
        im = im.convert("RGB")
    a = np.asarray(im)
    del im  # before the BGR copy: one copy fewer held at once
    return cv2.cvtColor(a, cv2.COLOR_RGB2BGR)


def decode_images(data: bytes) -> list[np.ndarray]:
    """Every page of an image file (see decode_image). All in memory at once: for small files and tests only."""
    return [decode_image(data, i) for i in range(image_frame_count(data))]


def encode_image(img: np.ndarray, photo: bool) -> tuple[bytes, str]:
    if photo:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])
        return buf.tobytes(), "jpg"
    ok, buf = cv2.imencode(".png", img, [cv2.IMWRITE_PNG_COMPRESSION, 3])
    return buf.tobytes(), "png"


def _page_has_text(page) -> bool:
    tp = page.get_textpage()
    txt = tp.get_text_bounded() or ""
    tp.close()
    return sum(ch.isalnum() for ch in txt) >= 30 and text_layer_garbage(txt) < 0.08


def _render_scan(page) -> np.ndarray:
    w, h = page.get_size()
    scale = 300 / 72
    if w * h * scale * scale > MAX_PIXELS:
        scale = (MAX_PIXELS / (w * h)) ** 0.5
    bmp = page.render(scale=scale)
    return cv2.cvtColor(np.asarray(bmp.to_pil().convert("RGB")), cv2.COLOR_RGB2BGR)


def pdf_page_kinds(data: bytes, digital: bool = False) -> list[dict]:
    """Per page: has a real text layer? -> pdf_text, else image (rendered later, per page, by render_pdf_scan).
    Cheap: nothing is rendered, so a 200-page scan is split in seconds and without holding 200 bitmaps.
    digital: the PDF was made from an office file, so no page is a scan or photo, however little text it has
    (a slide with a short title, a small table); pictures in it are OCRed on their own (pdf_page_images)."""
    doc = pdfium.PdfDocument(data)
    try:
        out = []
        for i in range(len(doc)):
            page = doc[i]
            out.append({"kind": "pdf_text" if digital or _page_has_text(page) else "image", "index": i})
            page.close()
        return out
    finally:
        doc.close()


MIN_IMAGE_PX = 64  # smaller pictures (icons, bullets, lines) hold no readable text
MIN_IMAGE_SHARE = 0.01  # of the page area, as shown
MAX_IMAGES = 20  # per page
# letters and digits of invisible text over a picture from which it counts as read already: a scan with the OCR
# text layer the scanner (app) put on it. Invisible text over a picture is what OCR programs write, nothing else.
COVERED_CHARS = 20
_INVISIBLE = (pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE, pdfium_c.FPDF_TEXTRENDERMODE_CLIP)


def _pixel_mapper(page, scale: float):
    """A function taking a rectangle in the page's own coordinates (left, bottom, right, top in points, y up: as the
    text layer and the page objects give them) to (x0, y0, x1, y1) pixels of the page as drawn at `scale`, with
    the page's /Rotate and crop box applied exactly as pdfium draws it. Boxes taken as x * scale, (height - y) *
    scale were right only on an unturned page: on a landscape page stored turned (/Rotate 90) they came out
    sideways and above the page, so highlights and selection missed the words."""
    k = 64  # pdfium answers in whole device pixels: asked for a page 64 times larger, the map is exact enough
    w, h = page.get_size()  # as shown, i.e. turned
    size = (max(1, round(w * scale * k)), max(1, round(h * scale * k)))

    def dev(x: float, y: float) -> tuple[float, float]:
        dx, dy = ctypes.c_int(), ctypes.c_int()
        pdfium_c.FPDF_PageToDevice(page.raw, 0, 0, size[0], size[1], 0, x, y, ctypes.byref(dx), ctypes.byref(dy))
        return dx.value / k, dy.value / k

    (ox, oy), (ax, ay), (bx, by) = dev(0, 0), dev(1000, 0), dev(0, 1000)
    xx, xy, yx, yy = (ax - ox) / 1000, (ay - oy) / 1000, (bx - ox) / 1000, (by - oy) / 1000

    def to_px(left: float, bottom: float, right: float, top: float) -> tuple[float, float, float, float]:
        xs = [ox + x * xx + y * yx for x in (left, right) for y in (bottom, top)]
        ys = [oy + x * xy + y * yy for x in (left, right) for y in (bottom, top)]
        return min(xs), min(ys), max(xs), max(ys)
    return to_px


def _invisible_chars(page) -> list[tuple[float, float]]:
    """Where the page's invisible letters and digits are (centres, page coordinates)."""
    tp = page.get_textpage()
    try:
        out = []
        for i in range(tp.count_chars()):
            if pdfium_c.FPDFText_GetTextRenderMode(tp.raw, i) not in _INVISIBLE:
                continue
            if not chr(pdfium_c.FPDFText_GetUnicode(tp.raw, i) or 32).isalnum():
                continue
            left, bottom, right, top = tp.get_charbox(i)
            out.append(((left + right) / 2, (bottom + top) / 2))
        return out
    finally:
        tp.close()


def pdf_page_images(data: bytes, index: int, dpi: int = 150) -> tuple[list[tuple[np.ndarray, tuple, int]], int]:
    """The pictures placed on a PDF page that may hold text, at their own resolution, each with where it is shown
    (x0, y0, x1, y1 in pixels of the page drawn at `dpi`) and how far it is turned there (the page's /Rotate,
    clockwise). Biggest first. And how many pictures were left out as read already: a scanned page with the text
    layer of the scanner's OCR (a "sandwich" PDF, as scanner apps and office scanners make them) has its text in
    that layer; reading the scan again put every word on the page twice."""
    doc = pdfium.PdfDocument(data)
    try:
        page = doc[index]
        pw, ph = page.get_size()
        to_px = _pixel_mapper(page, dpi / 72)
        turn = page.get_rotation()
        hidden = None
        found, covered = [], 0
        for obj in page.get_objects(filter=(pdfium_c.FPDF_PAGEOBJ_IMAGE,), max_depth=5):
            try:
                left, bottom, right, top = obj.get_pos()
                shown = max(0.0, right - left) * max(0.0, top - bottom)
                if shown < MIN_IMAGE_SHARE * pw * ph:
                    continue
                if hidden is None:
                    hidden = _invisible_chars(page)
                if sum(left <= x <= right and bottom <= y <= top for x, y in hidden) >= COVERED_CHARS:
                    covered += 1
                    continue
                # too small to hold text, told from its header before decoding: pdfium aborts the process (not
                # an exception) taking the raw pixels of some tiny images (a 1x1 indexed fill stretched as a box)
                md = obj.get_metadata()
                if min(md.width, md.height) < MIN_IMAGE_PX:
                    continue
                try:  # the picture's own pixels (rendering it gives only its size as shown, at 72 dpi)
                    pil = obj.get_bitmap(render=False).to_pil()
                except Exception:  # noqa: BLE001 - a format pdfium hands out only rendered
                    pil = obj.get_bitmap(render=True).to_pil()
                arr = np.asarray(pil.convert("RGB"))
            except Exception:  # noqa: BLE001 - an image pdfium cannot decode is skipped, the page text is kept
                continue
            if min(arr.shape[:2]) < MIN_IMAGE_PX:
                continue
            found.append((shown, cv2.cvtColor(arr, cv2.COLOR_RGB2BGR), to_px(left, bottom, right, top)))
        page.close()
        found.sort(key=lambda f: -f[0])
        return [(img, box, turn) for _, img, box in found[:MAX_IMAGES]], covered
    finally:
        doc.close()


def render_pdf_scan(data: bytes, index: int) -> np.ndarray:
    """One image page of a PDF at 300 dpi (capped at MAX_PIXELS)."""
    doc = pdfium.PdfDocument(data)
    try:
        page = doc[index]
        try:
            return _render_scan(page)
        finally:
            page.close()
    finally:
        doc.close()


def render_pdf_page(data: bytes, index: int, dpi: int = 150) -> np.ndarray:
    doc = pdfium.PdfDocument(data)
    try:
        page = doc[index]
        img = page.render(scale=dpi / 72).to_pil().convert("RGB")
        page.close()
        return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)
    finally:
        doc.close()


def pdf_page_words(data: bytes, index: int, dpi: int = 150) -> tuple[str, list[dict]]:
    """Text and word boxes (in pixels of the page drawn at `dpi`) from a PDF text layer."""
    doc = pdfium.PdfDocument(data)
    try:
        page = doc[index]
        to_px = _pixel_mapper(page, dpi / 72)
        tp = page.get_textpage()
        n = tp.count_chars()
        text = tp.get_text_bounded() or ""
        words, cur, box, line = [], [], None, 0
        prev_y = None

        def flush():
            if cur:
                x0, y0, x1, y1 = to_px(*box)
                words.append({"text": "".join(cur), "conf": 100.0, "line": line, "block": 1, "par": 1,
                              "box": [int(x0), int(y0), int(x1 - x0), int(y1 - y0)]})

        for i in range(n):
            ch = tp.get_text_range(i, 1)
            if not ch or ch.isspace():
                flush()
                cur, box = [], None
                if ch in ("\n", "\r"):
                    line += 1
                continue
            l, b, r, t = tp.get_charbox(i)
            if prev_y is not None and abs(b - prev_y) > (t - b) * 0.8 and cur:
                flush()
                cur, box = [], None
                line += 1
            prev_y = b
            cur.append(ch)
            box = (l, b, r, t) if box is None else (min(box[0], l), min(box[1], b), max(box[2], r), max(box[3], t))
        flush()
        tp.close()
        page.close()
        return text, words
    finally:
        doc.close()


_BOMS = ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe\x00\x00", "utf-32-le"), (b"\x00\x00\xfe\xff", "utf-32-be"),
         (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))


def decode_text(data: bytes) -> tuple[str, str]:
    """A plain-text file as (text, encoding). A BOM decides; else UTF-8 when it decodes; else the legacy
    single-byte encoding (Russian Windows / DOS, Latin) whose result has the most letters."""
    for bom, enc in _BOMS:
        if data.startswith(bom):
            return _clean_text(data[len(bom):].decode(enc, errors="replace")), enc
    try:
        return _clean_text(data.decode("utf-8")), "utf-8"
    except UnicodeDecodeError:
        pass

    def score(s: str) -> float:
        # Cyrillic decoded with the wrong code page mixes case oddly and box-drawing / symbol characters; the right
        # one gives mostly letters, with lowercase after lowercase
        letters = sum(c.isalpha() for c in s)
        odd = sum(not (c.isalnum() or c.isspace() or c in ".,;:!?-–—()[]\"'«»№%/\\+=*&@#$_<>|~`^{}") for c in s)
        low_pairs = sum(a.islower() and b.islower() for a, b in zip(s, s[1:]))
        return letters + low_pairs - 3 * odd

    cands = [(data.decode(enc, errors="replace"), enc) for enc in ("cp1251", "cp866", "koi8-r", "cp1252")]
    best = max(cands, key=lambda c: score(c[0][:20000]))
    return _clean_text(best[0]), best[1]


def _clean_text(s: str) -> str:
    return s.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")


# LibreOffice opens untrusted files (from chats too), and a document can make it pull other files into the PDF it
# writes (linked sections, images, OLE links). So it runs as `nobody` with an empty environment: it cannot read the
# worker's environment, which holds the database password and the other secrets (/proc/<pid>/environ is readable
# only by the same user), nor the stored documents (the data directory is root-only, see storage.py).
SANDBOX_UID = SANDBOX_GID = 65534  # nobody / nogroup


def _sandboxed(d: str) -> dict:
    """subprocess.run arguments that run a program as `nobody` in the directory d (made its own), without the
    worker's environment. Only possible as root (the containers run as root); otherwise only the environment goes."""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": d, "LANG": "C.UTF-8"}
    if os.geteuid() != 0:
        return {"env": env}
    for root, dirs, files in os.walk(d):
        for n in [root] + [os.path.join(root, x) for x in dirs + files]:
            os.chown(n, SANDBOX_UID, SANDBOX_GID)
    return {"env": env, "user": SANDBOX_UID, "group": SANDBOX_GID, "extra_groups": [], "umask": 0o077}


CSV_SEPARATORS = ",;\t|"


def csv_separator(text: str) -> str:
    """The field separator of a CSV file: the candidate found the same number of times (and at least once) on the
    most of its first lines, outside quotes. Russian Excel writes ";" (the comma is the decimal separator there)."""
    lines = [ln for ln in text.split("\n")[:50] if ln.strip()]
    best, best_score = ",", 0
    for sep in CSV_SEPARATORS:
        counts = []
        for ln in lines:
            n, quoted = 0, False
            for ch in ln:
                if ch == '"':
                    quoted = not quoted
                elif ch == sep and not quoted:
                    n += 1
            counts.append(n)
        if not counts or max(counts) == 0:
            continue
        common = max(set(counts), key=counts.count)
        score = counts.count(common) * (common > 0)
        if score > best_score:
            best, best_score = sep, score
    return best


def _csv_for_libreoffice(data: bytes) -> tuple[bytes, str]:
    """A CSV file as UTF-8 and LibreOffice's import options for it. Without them LibreOffice read every CSV as a
    Western single-byte file with comma separators: UTF-8 Russian text came out as "Ð¡ÑƒÐ¼Ð¼Ð°"."""
    text, _ = decode_text(data)  # BOM, UTF-8, or the legacy Russian / Western code page that reads best
    # options: separator (ASCII code), text delimiter " (34), character set UTF-8 (76), start at line 1
    return text.encode("utf-8"), f"--infilter=Text - txt - csv (StarCalc):{ord(csv_separator(text))},34,76,1"


# LibreOffice profile settings for converting untrusted files: no content is fetched from the network. A document
# can link pictures (and other content) by URL, and LibreOffice fetched them while converting: anyone who could send
# a file made the server call any address it can reach (the database, Redis and API containers included) and told
# the sender's server when the file was opened. Untrusted links are blocked, and every protocol goes to a proxy
# that is not there (port 9 on the container itself), in case a link gets past the block.
_NO_NETWORK = [("/org.openoffice.Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
               ("/org.openoffice.Inet/Settings", "ooInetProxyType", "2"),
               ("/org.openoffice.Inet/Settings", "ooInetNoProxy", "")] + [
    ("/org.openoffice.Inet/Settings", f"ooInet{p}Proxy{k}", v)
    for p in ("HTTP", "HTTPS", "FTP") for k, v in (("Name", "127.0.0.1"), ("Port", "9"))]


def _write_profile(profile_dir: str) -> None:
    os.makedirs(os.path.join(profile_dir, "user"), exist_ok=True)
    items = "".join(f'<item oor:path="{path}"><prop oor:name="{name}" oor:op="fuse"><value>{value}</value></prop></item>\n'
                    for path, name, value in _NO_NETWORK)
    with open(os.path.join(profile_dir, "user", "registrymodifications.xcu"), "w") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<oor:items xmlns:oor="http://openoffice.org/2001/registry" '
                'xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
                f"{items}</oor:items>\n")


def office_to_pdf(data: bytes, filename: str) -> bytes:
    ext = os.path.splitext(filename)[1].lower() or ".bin"
    opts = []
    if ext == ".csv":
        data, infilter = _csv_for_libreoffice(data)
        opts = [infilter]
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "input" + ext)
        with open(src, "wb") as f:
            f.write(data)
        _write_profile(os.path.join(d, "profile"))
        prof = f"file://{d}/profile"
        r = subprocess.run(["soffice", f"-env:UserInstallation={prof}", "--headless", "--norestore", *opts,
                            "--convert-to", "pdf", "--outdir", d, src], capture_output=True, timeout=300,
                           **_sandboxed(d))
        out = os.path.join(d, "input.pdf")
        if r.returncode != 0 or not os.path.exists(out):
            raise OfficeConversionFailed("libreoffice conversion failed: " + r.stderr.decode(errors="replace")[-300:])
        with open(out, "rb") as f:
            return f.read()


_TOKEN = re.compile(r"\S+")


def text_layer_garbage(text: str) -> float:
    """Share of suspicious tokens in a PDF text layer (broken font encodings produce e.g. 'tloeOfpOylmReno',
    'E9ATERINA', 'o:nership'). High values -> ignore the text layer and OCR the page image instead."""
    toks = [t.strip(".,;:()[]\"'«»!?") for t in _TOKEN.findall(text)]
    toks = [t for t in toks if len(t) >= 4 and any(c.isalpha() for c in t)]
    if not toks:
        return 0.0
    bad = 0
    for t in toks:
        inner_upper = any(a.islower() and b.isupper() for a, b in zip(t, t[1:]))
        digit_in_word = any(c.isdigit() for c in t) and sum(c.isalpha() for c in t) >= 3 and \
            any(a.isalpha() and b.isdigit() and c.isalpha() for a, b, c in zip(t, t[1:], t[2:]))
        punct_in_word = any(a.isalpha() and b in ":;|" and c.isalpha() for a, b, c in zip(t, t[1:], t[2:]))
        bad += inner_upper or digit_in_word or punct_in_word
    return bad / len(toks)
