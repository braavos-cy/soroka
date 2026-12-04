"""Searchable PDFs, put together when they are downloaded: none is stored.

An image page keeps its processed image (render_key) and the invisible OCR text Tesseract laid out over it
(text_pdf_key: a one-page PDF holding only that text, a few KB). Its PDF page is the text page with the image drawn
under the text. A JPEG goes into a PDF as it is (a PDF holds JPEG data unchanged), so nothing is decoded or
re-encoded and nothing is lost. A born-digital page is copied from its source PDF.

The page image used to be stored three times (the render, the page PDF, the document PDF): a scanned PDF took
about 12 times its own size on disk."""
import contextlib
import io
import os
import tempfile
import zlib
from pathlib import Path

import pikepdf
from pikepdf import Name
from PIL import Image

from . import models as m
from .storage import storage


def has_pdf(page: m.Page) -> bool:
    """The page has a PDF page: a processed image or born-digital page (not a photo stopped as not a document, not a
    plain-text file, not a page that has not been processed yet)."""
    return page.kind in ("image", "pdf_text") and page.render_key is not None


def write_pdf(pages: list[m.Page]) -> Path | None:
    """The searchable PDF of these pages, in order, written to a temporary file under DATA_DIR/tmp: the caller deletes
    it once sent (the scheduler removes any left behind). None when no page has a PDF page."""
    pages = [p for p in pages if has_pdf(p) and storage().exists(p.render_key)]
    if not pages:
        return None
    tmp_dir = storage().root / "tmp"
    tmp_dir.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=tmp_dir, suffix=".pdf")
    os.close(fd)
    try:
        # every source stays open until the result is saved (its pages are copied then)
        with contextlib.ExitStack() as stack:
            out = stack.enter_context(pikepdf.new())
            sources: dict[int, pikepdf.Pdf] = {}
            for p in pages:
                if p.kind == "pdf_text":
                    src = sources.get(p.file_original_id)
                    if src is None:  # opened from the file, not read into memory (a source can be 100 MB)
                        fo = p.file
                        src = stack.enter_context(pikepdf.open(storage().path(fo.rendition_key or fo.blob_key)))
                        sources[p.file_original_id] = src
                    out.pages.append(src.pages[p.source_index])
                else:
                    _image_page(out, p, stack)
            out.save(tmp)
    except BaseException:
        os.unlink(tmp)
        raise
    return Path(tmp)


def _image_page(out: pikepdf.Pdf, p: m.Page, stack: contextlib.ExitStack) -> None:
    data = storage().get(p.render_key)
    xobj, w, h, dpi = _image_xobject(out, data)
    if p.text_pdf_key and storage().exists(p.text_pdf_key):
        text = stack.enter_context(pikepdf.open(io.BytesIO(storage().get(p.text_pdf_key))))
        out.pages.append(text.pages[0])
        page = out.pages[-1]
    else:  # no text layer (nothing was recognised and stored): the image alone, at its own resolution
        page = out.add_blank_page(page_size=(w * 72 / dpi, h * 72 / dpi))
    x0, y0, x1, y1 = (float(v) for v in page.mediabox)
    pw, ph = x1 - x0, y1 - y0
    # the image fills the page, under the text (Tesseract made the text page from the image at its dpi). Its size as
    # Tesseract's own PDF has it: from the image, to 1/1000 pt (the page box is rounded to 1/100 pt). A viewer snaps
    # the image to whole pixels, and drawn a fraction of a point smaller it moved by a pixel on screen.
    if abs(w * 72 / dpi - pw) < 0.05 and abs(h * 72 / dpi - ph) < 0.05:
        pw, ph = w * 72 / dpi, h * 72 / dpi
    name = page.add_resource(xobj, Name.XObject, prefix="Im")
    draw = f"q {pw:.3f} 0 0 {ph:.3f} {x0:.3f} {y0:.3f} cm {name} Do Q\n".encode()
    page.contents_add(pikepdf.Stream(out, draw), prepend=True)


def _image_xobject(pdf: pikepdf.Pdf, data: bytes) -> tuple[pikepdf.Stream, int, int, float]:
    """(image XObject, width, height, dpi) of a page image. A JPEG goes in as it is; a PNG (black-and-white cleanup)
    is stored losslessly, as 1 bit per pixel when it holds only black and white."""
    im = Image.open(io.BytesIO(data))
    w, h = im.size
    dpi = float((im.info.get("dpi") or (300, 300))[0]) or 300.0
    if im.format == "JPEG" and im.mode in ("L", "RGB"):
        return pikepdf.Stream(pdf, data, Type=Name.XObject, Subtype=Name.Image, Width=w, Height=h,
                              ColorSpace=Name.DeviceGray if im.mode == "L" else Name.DeviceRGB,
                              BitsPerComponent=8, Filter=Name.DCTDecode), w, h, dpi
    if im.mode not in ("1", "L", "RGB"):
        im = im.convert("RGB")
    if im.mode == "L":
        colors = im.getcolors(2)  # None: more than two
        if colors is not None and {c for _, c in colors} <= {0, 255}:
            im = im.convert("1", dither=Image.Dither.NONE)
    # PIL packs mode "1" rows to whole bytes with 1 = white, as a 1-bit DeviceGray PDF image is read
    bpc = 1 if im.mode == "1" else 8
    cs = Name.DeviceRGB if im.mode == "RGB" else Name.DeviceGray
    return pikepdf.Stream(pdf, zlib.compress(im.tobytes(), 6), Type=Name.XObject, Subtype=Name.Image, Width=w,
                          Height=h, ColorSpace=cs, BitsPerComponent=bpc, Filter=Name.FlateDecode), w, h, dpi
