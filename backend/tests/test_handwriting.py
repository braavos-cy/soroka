import io
import os
import tempfile
from datetime import datetime

import cv2
import numpy as np

from soroka.pipeline import handwriting as H
from soroka.pipeline import ocr as O


def _settings(monkeypatch, on=True, a=1, b=7):
    vals = {"handwriting_reading": on, "handwriting_from_hour": a, "handwriting_to_hour": b}
    monkeypatch.setattr(H.appsettings, "get", lambda db, k: vals[k])


def _at(hour):
    return datetime(2026, 12, 18, hour, 30, tzinfo=H.TIMEZONE)


def test_reading_hours(monkeypatch):
    _settings(monkeypatch)
    assert [h for h in range(24) if H.in_window(None, _at(h))] == [1, 2, 3, 4, 5, 6]
    assert H.window_end(None, _at(3)) == _at(7).replace(minute=0)
    _settings(monkeypatch, a=22, b=6)  # across midnight
    assert [h for h in range(24) if H.in_window(None, _at(h))] == [0, 1, 2, 3, 4, 5, 22, 23]
    _settings(monkeypatch, on=False)
    assert not H.in_window(None, _at(3))


def _w(text, x, conf=90, line=1, y=100, h=30):
    return {"text": text, "raw": text, "conf": conf, "box": [x, y, 20 * len(text), h], "block": 1, "par": 1, "line": line}


def test_weak_lines_are_those_tesseract_read_badly():
    good = [_w("Протокол", 10), _w("прочитан", 200)]
    bad = [_w("Мьыеснерёва", 10, conf=30, line=2, y=200), _w("ГУ", 300, conf=40, line=2, y=200)]
    short = [_w("А.А.", 10, conf=10, line=3, y=300)]
    done = [dict(x, line=4, y=400, hw=True) for x in bad]
    keys = [k for k, _ in H.weak_lines(good + bad + short + done)]
    assert keys == [(1, 1, 2)]
    few = [_w("Хех", 10, conf=20, line=5, y=500), _w("NO", 100, conf=20, line=5, y=500)]  # handwriting read as junk
    assert [k for k, _ in H.weak_lines(few)] == []
    assert [k for k, _ in H.weak_lines(few, H.MIN_LETTERS_HANDWRITTEN)] == [(1, 1, 5)]


def test_crop_stops_short_of_the_next_lines():
    box = [100, 200, 500, 240]
    above, below = [100, 150, 500, 198], [120, 245, 480, 280]
    cb = H.crop_box(box, [box, above, below], 1000, 1000)
    assert cb == [92, 199, 508, 244]
    assert H.crop_box(box, [box], 1000, 1000) == [92, 192, 508, 248]


def test_words_take_the_old_boxes_or_share_the_line():
    old = [_w("Мьыес", 300), _w("ГУ", 10)]
    assert H.place_words(["ГУ", "Министерства"], old, [10, 100, 400, 130]) == [old[1]["box"], old[0]["box"]]
    boxes = H.place_words(["ab", "cdef"], old[:1], [0, 100, 700, 130])
    assert boxes == [[0, 100, 200, 30], [300, 100, 400, 30]]


def test_reading_is_cleaned_and_checked():
    assert H.clean_reading("```\nне  имею\n```") == "не имею"
    assert H.clean_reading("«Протокол прочитан»") == "Протокол прочитан"
    assert H.clean_reading("Алексе\u0301й ά") == "Алексей ά"
    assert H.trusted("не имею", [0, 0, 300, 40])
    assert not H.trusted("...", [0, 0, 300, 40])
    assert not H.trusted("слово " * 60, [0, 0, 300, 40])  # far more than a short line holds
    assert not H.trusted("всё, всё, всё, всё, всё", [0, 0, 3000, 40])
    assert not H.trusted("12345678901234567890", [0, 0, 3000, 40])
    assert H.trusted("Телефон 8-495-955-96-48", [0, 0, 3000, 40])


def test_classifier_scores_a_line():
    img = np.full((60, 600), 255, np.uint8)
    cv2.putText(img, "Printed text line", (10, 45), cv2.FONT_HERSHEY_SIMPLEX, 1.2, 0, 2)
    s = H.handwriting_score(img)
    assert 0.0 <= s <= 1.0
    assert H.handwriting_score(np.full((40, 3000), 255, np.uint8)) <= 1.0  # long lines go in windows


def test_line_is_replaced_in_the_text_layer():
    import pypdfium2 as pdfium
    img = np.full((400, 1200), 255, np.uint8)
    cv2.putText(img, "FIRST LINE HERE", (40, 120), cv2.FONT_HERSHEY_SIMPLEX, 2, 0, 4)
    cv2.putText(img, "SECOND LINE THERE", (40, 280), cv2.FONT_HERSHEY_SIMPLEX, 2, 0, 4)
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "p.png")
        cv2.imwrite(p, img)
        res = O.ocr(p, "eng", 150)
    lines: dict = {}
    for wd in res["words"]:
        lines.setdefault((wd["block"], wd["par"], wd["line"]), []).append(wd)
    first = min(lines.values(), key=lambda ws: ws[0]["box"][1])
    box = H.line_box(first)
    k = (first[0]["block"], first[0]["par"], first[0]["line"])
    new = [{"text": t, "box": b, "block": k[0], "par": k[1], "line": k[2]}
           for t, b in zip(["новая", "строка"], H.place_words(["новая", "строка"], [], box))]
    words = [w for w in res["words"] if (w["block"], w["par"], w["line"]) != k]
    pdf = O.text_layer_from_words(res["pdf"], new + words, 150)
    text = pdfium.PdfDocument(io.BytesIO(pdf))[0].get_textpage().get_text_bounded()
    assert "новая строка" in text
    assert "FIRST" not in text and "SECOND" in text
