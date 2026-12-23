import cv2
import numpy as np
import pytest

from soroka.pipeline import cv as C


def _inside(quad, img) -> bool:
    h, w = img.shape[:2]
    return all(0 <= x <= w - 1 and 0 <= y <= h - 1 for x, y in quad)


def test_detected_crops_stay_inside_the_picture():
    """A page reaching the photo's edges: the detector that erodes the paper and pushes its sides back out put them
    past the edge."""
    img = np.full((1400, 1000, 3), (60, 80, 110), np.uint8)
    img[0:1300, 0:900] = (225, 230, 232)
    for y in range(150, 1150, 40):
        img[y:y + 6, 100:800] = (40, 40, 40)
    cands, _, _, _ = C.detect_boundary(img)
    assert any(c.method == "paper_region" for c in cands)
    assert all(_inside(c.value["quad"], img) for c in cands)


def test_trimmed_crop_stays_inside_the_picture():
    img = np.full((1400, 1000, 3), (225, 230, 232), np.uint8)
    quad, _ = C.refine_quad(img, [[-30, -20], [1030, -10], [1020, 1430], [-15, 1420]])
    assert _inside(quad, img)


@pytest.mark.parametrize("deg", range(-90, 91, 15))
def test_corner_order_on_turned_pages(deg):
    """Every corner once, clockwise: at 45 degrees one was taken twice."""
    r = np.deg2rad(deg)
    q = (np.array([[-200, -300], [200, -300], [200, 300], [-200, 300]]) @ np.array(
        [[np.cos(r), np.sin(r)], [-np.sin(r), np.cos(r)]]) + 500).astype(np.float32)
    o = C.order_quad(q[[2, 0, 3, 1]])
    assert len({tuple(p) for p in o}) == 4
    assert abs(cv2.contourArea(o) - 240000) < 10 and cv2.contourArea(o, True) > 0
    assert o.sum(1).argmin() == 0
