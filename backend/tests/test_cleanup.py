import cv2
import numpy as np

from soroka.pipeline import cv as C


def _page(blocks=()):
    """A warm-tinted page under uneven light (darker to the right), with a few text lines and the given blocks
    ((y0, y1), (x0, x1), BGR colour)."""
    img = np.full((1400, 1000, 3), (200, 215, 220), np.uint8)
    for y in range(560, 640, 16):
        img[y:y + 4, 500:950] = (40, 40, 40)
    for (y0, y1), (x0, x1), c in blocks:
        img[y0:y1, x0:x1] = c
    return (img * np.linspace(1.0, 0.75, img.shape[1])[None, :, None]).astype(np.uint8)


RED = ((200, 500), (100, 400), (60, 60, 200))  # a red stamp, far wider than the background window
DARK = ((200, 450), (600, 850), (70, 70, 70))  # a dark grey photo


def test_text_page_is_the_same_shown_and_read():
    shown, read = C.cleanup_pair(_page(), "color", 1.0)
    assert shown is read
    assert shown[50, 50].min() >= 250 and shown[50, 950].min() >= 250  # the paper is white on both sides
    assert shown[562, 700].max() < 80  # the text stays dark


def test_wide_coloured_area_keeps_its_colour_in_the_middle():
    shown, read = C.cleanup_pair(_page([RED]), "color", 1.0)
    b, g, r = (int(v) for v in shown[350, 250])
    assert r > 180 and g < 110 and b < 110  # red, not the white hole it used to be
    edge = shown[202, 250].astype(int)
    assert np.abs(shown[350, 250].astype(int) - edge).max() < 25  # as at its edge
    assert read[350, 250].min() >= 240  # OCR reads it whitened away, as before


def test_wide_dark_area_stays_dark_and_text_contrast_is_kept():
    shown, read = C.cleanup_pair(_page([DARK]), "gray", 1.0)
    assert shown[325, 725] < 120  # the photo is not turned white
    assert read[325, 725] > 240
    assert shown[562, 700] < 60 and shown[50, 50] > 245  # the stretch still uses the page's own levels


def test_read_image_is_the_plain_whitening():
    img = _page([RED, DARK])
    plain = C._divided(img, C._plain_levels(img))
    assert np.array_equal(C.whiten(img, fill=False), plain)
    assert np.array_equal(C.cleanup_pair(img, "color", 1.0)[1], plain)


def test_bw_shows_the_plain_whitening():
    shown, read = C.cleanup_pair(_page([RED, DARK]), "bw", 1.0)
    assert shown is read and set(np.unique(shown)) <= {0, 255}
    assert shown[325, 725] == 255  # a photo kept dark was a black silhouette in black and white


def test_grey_page_and_coloured_paper():
    g = cv2.cvtColor(_page([DARK]), cv2.COLOR_BGR2GRAY)
    shown, read = C.cleanup_pair(g, "gray", 1.0)
    assert shown.shape == g.shape and shown[325, 725] < 120
    pink = np.full((800, 600, 3), (180, 160, 230), np.uint8)  # all of it "coloured": nothing to fill from
    shown, read = C.cleanup_pair(pink, "color", 1.0)
    assert shown is read and shown.min() >= 250
