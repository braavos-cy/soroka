import cv2
import numpy as np
import pytest

from soroka.pipeline import cropvote as V
from soroka.pipeline import cv as C

H, W = 400, 300
PAGE, LARGE = (60, 40, 160, 340), (60, 40, 262, 340)  # x0, y0, x1, y1; LARGE: the page and as much again beside it


def _mask(box) -> np.ndarray:
    x0, y0, x1, y1 = box
    m = np.zeros((H, W), np.uint8)
    m[y0:y1, x0:x1] = 1
    return m


def _quad(box) -> np.ndarray:
    x0, y0, x1, y1 = box
    return np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], np.float32)


def _turned_back(rot: int, m: np.ndarray) -> np.ndarray:
    """The upright mask as MobileSAM would return it on the turned picture."""
    return m if rot == 0 else cv2.rotate(m, V.PM.ROTATE[rot][0])


@pytest.fixture
def answers(monkeypatch):
    """Both models replaced: `sam` / `corners`: the box each turn answers with (None: nothing found)."""
    def use(sam, corners):
        seen = {"sam": 0, "tries": []}
        order = iter(zip(V.ROTATIONS, sam))

        def outline(img, force):
            rot, box = next(order)
            seen["sam"] += 1
            return (None if box is None else _turned_back(rot, _mask(box))), {}

        def find(img, rot, border):
            seen["tries"].append((rot, border))
            box = corners[V.ROTATIONS.index(rot)]
            if callable(box):
                box = box(border)
            return None if box is None else _quad(box)
        monkeypatch.setattr(V.PM, "_outline_mask", outline)
        monkeypatch.setattr(V, "_corners", find)
        return seen
    return use


IMG = np.full((H, W, 3), 128, np.uint8)


def test_all_agree_stops_early(answers):
    seen = answers([PAGE] * 4, [PAGE] * 4)
    v = V.find_page(IMG)
    assert v["sure"] and v["agree"] == v["found"] == 5 and seen["sam"] == 1
    assert np.allclose(v["quad"], _quad(PAGE))


def test_five_of_eight_are_enough_four_are_not(answers):
    other = (10, 10, 290, 120)
    answers([other, other, other, PAGE], [PAGE] * 4)
    v = V.find_page(IMG)
    assert v["sure"] and v["agree"] == 5 and v["found"] == 8
    answers([other] * 4, [PAGE] * 4)
    v = V.find_page(IMG)
    assert not v["sure"] and v["agree"] == 4 and v["half"] is None
    assert [n for n, _ in v["others"]] == [4]  # the other crop is offered too


def test_half_a_passport_goes_to_review(answers):
    answers([PAGE, PAGE, PAGE, LARGE], [PAGE, PAGE, PAGE, LARGE])
    v = V.find_page(IMG)
    assert v["agree"] == 6 and v["half"] and not v["sure"]
    assert np.allclose(v["quad"], _quad(PAGE))  # the suggestion stays what most agree on
    assert np.allclose(v["others"][0][1], _quad(LARGE))  # the whole spread is the first alternative


def test_no_corners_found_is_tried_again(answers):
    seen = answers([PAGE] * 4, [PAGE, PAGE, PAGE, lambda border: PAGE if border < 0.1 else None])
    assert V.find_page(IMG)["sure"]
    assert seen["tries"] == [(0, .2), (90, .2), (180, .2), (270, .2), (270, .2), (270, .05)]


def test_nothing_found(answers):
    answers([None] * 4, [None] * 4)
    v = V.find_page(IMG)
    assert v["quad"] is None and not v["sure"]


def test_only_outlines_give_their_corners(answers):
    answers([PAGE] * 4, [None] * 4)
    v = V.find_page(IMG)
    assert not v["sure"] and v["agree"] == 4
    assert np.abs(np.array(v["quad"]) - _quad(PAGE)).max() <= 4


@pytest.mark.parametrize("rot", V.ROTATIONS)
@pytest.mark.parametrize("border", (0.0, 0.2))
def test_corners_are_turned_back(monkeypatch, rot, border):
    """A stand-in model that sees a bright spot in every corner of a page: found in the right place in every turn."""
    img = np.zeros((400, 300, 3), np.uint8)
    want = np.array([[60, 80], [240, 80], [240, 330], [60, 330]], np.float32)
    for x, y in want:
        cv2.circle(img, (int(x), int(y)), 9, (255, 255, 255), -1)

    class Model:
        def get_inputs(self):
            return [type("I", (), {"name": "img"})]

        def run(self, _, feed):
            spots = (feed["img"][0, 0] > 0.5).astype(np.uint8)
            n, lbl = cv2.connectedComponents(spots)
            assert n == 5
            return [np.stack([(lbl == i).astype(np.float32) for i in range(1, 5)])[None]]
    monkeypatch.setattr(V.PM, "_session", lambda name: Model())
    got = V._corners(img, rot, border)
    assert np.abs(C.order_quad(got) - want).max() < 3
