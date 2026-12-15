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
