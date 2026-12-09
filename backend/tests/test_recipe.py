import pytest

from soroka.pipeline.recipe import apply_edit, default_recipe


def test_edit_marks_stage_manual_and_reset_restores():
    r = apply_edit(default_recipe(), "orientation", {"angle": 450})
    assert r["orientation"]["angle"] == 90 and r["orientation"]["manual"]
    back = apply_edit(r, "orientation", None, reset=True)
    assert back["orientation"] == default_recipe()["orientation"]


def test_edit_validation():
    with pytest.raises(ValueError):
        apply_edit(default_recipe(), "orientation", {"angle": 45})
    with pytest.raises(ValueError):
        apply_edit(default_recipe(), "outputs", {})
    assert apply_edit(default_recipe(), "deskew", {"angle": 40})["deskew"]["angle"] == 15.0


def test_large_pages_are_capped_and_bw_stays_bw():
    import numpy as np

    from soroka.pipeline.runner import RENDER_MAX_SIDE, _capped

    page = np.full((8000, 5000), 255, np.uint8)
    page[1000:1003, 100:4900] = 0  # a thin black line
    bw = _capped(page, True)
    assert max(bw.shape) == RENDER_MAX_SIDE
    assert set(np.unique(bw)) <= {0, 255}
    a4 = np.zeros((3508, 2480, 3), np.uint8)
    assert _capped(a4, False) is a4  # already small enough: untouched
