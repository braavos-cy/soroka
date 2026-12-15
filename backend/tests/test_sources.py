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
