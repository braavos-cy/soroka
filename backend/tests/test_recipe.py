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


@pytest.mark.parametrize("stage,value,code", [
    ("orientation", {"angle": None}, "bad_angle"),
    ("orientation", {"angle": "x"}, "bad_angle"),
    ("orientation", {"angle": 90.5}, "bad_angle"),
    ("deskew", {"angle": float("nan")}, "bad_angle"),
    ("cleanup", {"mode": "bw", "strength": [1]}, "bad_strength"),
    ("crop", {"quad": [[0, 0], [1, 0], [1, 1], [0, "inf"]]}, "bad_quad"),
    ("crop", {"quad": ["ab", "cd", "ef", "gh"]}, "bad_quad"),
    ("crop", {"polygon": [[0, 0], [1, 0], [1, 1], [0, None]]}, "bad_polygon"),
    ("dewarp", {"mesh": [1, 2]}, "bad_mesh"),
    ("dewarp", {"mesh": [[[0, 0], [1, 0]], [[0, 1], [2, 1]]]}, "bad_mesh"),
])
def test_bad_edit_values_are_value_errors(stage, value, code):
    with pytest.raises(ValueError, match=code):
        apply_edit(default_recipe(), stage, value)


def test_good_edit_values_still_work():
    r = apply_edit(default_recipe(), "crop", {"quad": [[0, 0], ["10", 0], [10, 10], [0, 10]]})
    assert r["crop"]["quad"][1] == [10.0, 0.0] and r["crop"]["mode"] == "quad"
    mesh = [[[0, 0], [1, 0]], [[0, 1], [1, 1]]]
    assert apply_edit(default_recipe(), "dewarp", {"mesh": mesh})["dewarp"]["mesh"] == mesh
    assert apply_edit(default_recipe(), "orientation", {"angle": 270.0})["orientation"]["angle"] == 270


def test_ocr_languages():
    r = default_recipe()
    assert apply_edit(r, "ocr", {"langs": "ell+eng"})["ocr"]["langs"] == "ell+eng"
    assert apply_edit(r, "ocr", {"langs": "rus+ell+xxx"})["ocr"]["langs"] == "rus+ell"
    assert apply_edit(r, "ocr", {"langs": "xxx"})["ocr"]["langs"] == "rus+eng"


def test_greek_script():
    from soroka.pipeline.ocr import detect_language, fix_lookalikes, mixed_script, real_words
    assert detect_language("Συμβόλαιο μίσθωσης κατοικίας στην Αθήνα")[0] == "el"
    assert detect_language("Договор аренды квартиры в Москве")[0] == "ru"
    assert mixed_script("2YMBOΛAIO") and not mixed_script("συμβόλαιο")
    assert fix_lookalikes("συµβαλλόμενοι") == "συμβαλλόμενοι" and fix_lookalikes("5µm") == "5µm"
    assert real_words([{"text": "συμβόλαιο", "conf": 90}, {"text": "μίσθωσης,", "conf": 90}]) == 2


def test_greek_lookalikes_in_greek_lines_only():
    from soroka.pipeline.ocr import greek_lookalikes

    def line(*ws):
        return [{"text": w} for w in ws]

    greek = greek_lookalikes(line("о", "μισθωτής", "πληρώνει", "TO", "μίσθωμα"))  # Cyrillic о, Latin TO
    assert [w["text"] for w in greek] == ["ο", "μισθωτής", "πληρώνει", "ΤΟ", "μίσθωμα"]
    half = line("ΝΑΙ/", "YES", "ΟΧΙ/", "NO")  # a bilingual form line keeps its English
    assert [w["text"] for w in greek_lookalikes(half)] == ["ΝΑΙ/", "YES", "ΟΧΙ/", "NO"]
    russian = line("Иванов", "А.А.")
    assert greek_lookalikes(russian) == russian


def test_crop_points_are_kept_inside_the_picture():
    pts = [[-20, -5], [120, 0], [100, 230], [10, 199.5]]
    want = [[0, 0], [99, 0], [99, 199], [10, 199]]
    assert apply_edit(default_recipe(), "crop", {"quad": pts}, size=(100, 200))["crop"]["quad"] == want
    assert apply_edit(default_recipe(), "crop", {"polygon": pts}, size=(100, 200))["crop"]["polygon"] == want
