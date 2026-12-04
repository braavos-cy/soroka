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
