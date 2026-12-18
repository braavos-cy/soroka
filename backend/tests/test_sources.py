import io

from PIL import Image

from soroka.pipeline import sources
from soroka.pipeline.sources import decode_image, decode_images, image_frame_count


def _tiff(frames: list[Image.Image]) -> bytes:
    buf = io.BytesIO()
    frames[0].save(buf, "TIFF", save_all=True, append_images=frames[1:], compression="tiff_lzw")
    return buf.getvalue()


def test_tiff_pages_are_counted_and_decoded_one_at_a_time():
    colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
    data = _tiff([Image.new("RGB", (40, 30), c) for c in colours])
    assert image_frame_count(data) == 3
    for i, (r, g, b) in enumerate(colours):
        assert tuple(decode_image(data, i)[5, 5]) == (b, g, r)  # BGR
    assert len(decode_images(data)) == 3


def test_frame_count_is_capped(monkeypatch):
    monkeypatch.setattr(sources, "MAX_FRAMES", 2)
    data = _tiff([Image.new("L", (8, 8), v) for v in (0, 100, 200)])
    assert image_frame_count(data) == 2


def test_large_pictures_are_scaled_to_the_pixel_cap(monkeypatch):
    monkeypatch.setattr(sources, "MAX_PIXELS", 10_000)
    for fmt in ("PNG", "JPEG"):
        buf = io.BytesIO()
        Image.new("RGB", (400, 300), (10, 20, 30)).save(buf, fmt)
        img = decode_image(buf.getvalue())
        assert img.shape[0] * img.shape[1] <= 10_000 and img.shape[2] == 3


def test_libreoffice_fetches_nothing_from_the_network():
    """A document linking a picture by URL is converted without the URL being requested."""
    import http.server
    import shutil
    import threading

    import pytest

    if not shutil.which("soffice"):
        pytest.skip("LibreOffice not installed")
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(404)
            self.end_headers()

        do_OPTIONS = do_HEAD = do_GET

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/linked.png"
    fodt = f'''<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
 xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
 office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.text"><office:body><office:text>
<text:p>Hello<draw:frame svg:width="2cm" svg:height="2cm"><draw:image xlink:href="{url}" xlink:type="simple"
 xlink:show="embed" xlink:actuate="onLoad"/></draw:frame></text:p></office:text></office:body></office:document>'''
    try:
        pdf = sources.office_to_pdf(fodt.encode(), "linked.odt")
    finally:
        srv.shutdown()
    assert pdf.startswith(b"%PDF") and hits == []


def _pdf(content: bytes, image: bool = False, rotate: int = 0) -> bytes:
    """A one-page PDF (A4) drawing `content`, with the font /F1 (Helvetica) and, if asked, a 400x200 grey picture
    /Im1 among its resources."""
    import pikepdf

    pdf = pikepdf.new()
    res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)))
    if image:
        im = pikepdf.Stream(pdf, bytes([200]) * (400 * 200))
        im.Type, im.Subtype, im.Width, im.Height = pikepdf.Name.XObject, pikepdf.Name.Image, 400, 200
        im.ColorSpace, im.BitsPerComponent = pikepdf.Name.DeviceGray, 8
        res.XObject = pikepdf.Dictionary(Im1=im)
    page = pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 595, 842], Resources=res,
                              Contents=pikepdf.Stream(pdf, content), Rotate=rotate)
    pdf.pages.append(pikepdf.Page(page))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


_LINES = b"".join(b"BT /F1 14 Tf 60 %d Td (Word boxes follow the page as it is shown %d) Tj ET\n" % (780 - 30 * i, i)
                  for i in range(10))


def test_word_boxes_land_on_the_words_on_turned_pages():
    """A page stored turned (/Rotate) is drawn turned: its word boxes must be where the words are drawn (they were
    in the unturned page's coordinates: sideways and above the page)."""
    import cv2
    import numpy as np

    from soroka.pipeline.sources import pdf_page_words, render_pdf_page

    for rot in (0, 90, 180, 270):
        data = _pdf(_LINES, rotate=rot)
        ink = cv2.cvtColor(render_pdf_page(data, 0, 100), cv2.COLOR_BGR2GRAY) < 128
        _, words = pdf_page_words(data, 0, 100)
        assert len(words) == 100
        boxed = np.zeros_like(ink)
        for w in words:
            x, y, bw, bh = w["box"]
            assert x >= 0 and y >= 0 and x + bw <= ink.shape[1] and y + bh <= ink.shape[0], (rot, w)
            boxed[y:y + bh + 2, x:x + bw + 2] = True
        assert (ink & boxed).sum() / ink.sum() > 0.97, rot


def test_a_scan_with_its_ocr_text_layer_is_not_read_again():
    """A picture under invisible text (a scanner's OCR layer) is read already; one with no text over it (a scan pasted
    into a document), or with visible text over it, is read."""
    from soroka.pipeline.sources import pdf_page_images

    pic = b"q 400 0 0 200 100 300 cm /Im1 Do Q\n"
    over = b"".join(b"BT 3 Tr /F1 10 Tf 110 %d Td (Recognised text of the scan) Tj ET\n" % (480 - 12 * i)
                    for i in range(5))
    images, covered = pdf_page_images(_pdf(pic + over, image=True), 0)
    assert (len(images), covered) == (0, 1)
    images, covered = pdf_page_images(_pdf(pic + _LINES, image=True), 0)  # visible text, not over the picture
    assert (len(images), covered) == (1, 0)
    (img, (x0, y0, x1, y1), turn), = images
    assert img.shape[:2] == (200, 400) and turn == 0
    # at 150 dpi, from the top: 100..500 pt across, 842 - 500 .. 842 - 300 pt down
    assert max(abs(a - b) for a, b in zip((x0, y0, x1, y1), (208.3, 712.5, 1041.7, 1129.2))) < 1
    images, covered = pdf_page_images(_pdf(pic + over.replace(b"3 Tr", b"0 Tr"), image=True), 0)
    assert (len(images), covered) == (1, 0)  # visible text over a picture: a caption, the picture may hold more


def test_pictures_too_large_to_decode_reduced_are_refused(monkeypatch):
    """A PNG (or TIFF, HEIC) is decoded at full size before it can be made smaller: one too large is refused before
    decoding. A JPEG is decoded reduced, whatever its size."""
    import pytest

    monkeypatch.setattr(sources, "MAX_PIXELS", 10_000)
    monkeypatch.setattr(sources, "MAX_DECODE_PIXELS", 50_000)
    for fmt, size, ok in (("PNG", (200, 200), True), ("PNG", (300, 200), False), ("JPEG", (400, 300), True)):
        buf = io.BytesIO()
        Image.new("RGB", size, (10, 20, 30)).save(buf, fmt)
        notes = []
        if ok:
            img = decode_image(buf.getvalue(), notes=notes)
            assert img.shape[0] * img.shape[1] <= 10_000
            assert notes == (["reduced"] if fmt == "PNG" else [])  # kept reduced at split time (runner._split)
        else:
            with pytest.raises(sources.ImageTooLarge):
                decode_image(buf.getvalue())


def test_a_cut_off_photo_gives_the_part_that_came():
    import numpy as np
    import pytest

    im = Image.fromarray(np.random.default_rng(1).integers(0, 255, (600, 400, 3), dtype=np.uint8))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    data = buf.getvalue()
    notes = []
    img = decode_image(data[:len(data) // 3], notes=notes)
    assert notes == ["truncated"] and img.shape[1] == 400 and 100 < img.shape[0] < 300
    with pytest.raises(sources.ImageUnreadable):  # headers only: nothing to show
        decode_image(data[:data.index(b"\xff\xda") + 14])
    assert decode_image(data, notes=notes).shape[:2] == (600, 400) and notes == ["truncated"]
