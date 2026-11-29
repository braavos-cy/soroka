"""Which way is up (stage 5, orientation), from the picture rather than the text.

Two models, because neither is enough alone (compared on hand-checked pages turned 0 / 90 / 180 / 270):
- PP-LCNet_x1_0_doc_ori (PaddlePaddle, Apache-2.0, 7 MB ONNX, ~15 ms): 4 classes, the content turned 0 / 90 /
  180 / 270 degrees clockwise. Nearly perfect on pages with text (99.7 %), close to guessing on nearly empty ones
  (passport spreads: 28 %).
- A "lying on its side?" classifier (docorient.json: logistic regression on the OpenCLIP embedding the document
  classifier uses, see docclass): judges the page by what it shows (a face, an emblem, the layout of a spread), so
  it also works on empty passport pages (27 of 28 right), but it cannot tell upright from upside down there.

Decision (estimate): PP-LCNet when it is sure and agrees with the classifier on the axis; otherwise the classifier
decides the axis, and within it a page is only turned upside down when PP-LCNet is very sure: a photo is almost
never taken upside down, so it stays as taken. A confident PP-LCNet the classifier contradicts goes to review.
"""
import functools
import json
import os

import cv2
import numpy as np

from . import cv as C
from . import docclass as D
from .pagemodel import MODELS_DIR, _session

MODEL = "docorient_pplcnet.onnx"
PROBE = os.path.join(os.path.dirname(__file__), "docorient.json")
PP_SURE = 0.9  # PP-LCNet's answer is taken as it is from this probability on (if the axis agrees)
FLIP_SURE = 0.9  # turned upside down only when PP-LCNet puts this much of the axis's probability on it
AXIS_CLEAR = 0.2  # sideways probability this far from 0.5 (below 0.3 / above 0.7): the axis is clear


def available() -> bool:
    return os.path.exists(os.path.join(MODELS_DIR, MODEL)) and os.path.exists(PROBE) and D.available()


@functools.lru_cache(maxsize=1)
def _probe() -> tuple[np.ndarray, float, str]:
    d = json.load(open(PROBE, encoding="utf-8"))
    return np.array(d["weights"], np.float32), float(d["bias"]), d["version"]


def pplcnet(img: np.ndarray) -> np.ndarray:
    """Probabilities that the content is turned 0, 90, 180, 270 degrees clockwise. Preprocessing as the model's
    inference.yml: RGB, shortest side 256, centre crop 224, ImageNet mean / std."""
    x = cv2.cvtColor(img, cv2.COLOR_GRAY2RGB if img.ndim == 2 else cv2.COLOR_BGR2RGB)
    h, w = x.shape[:2]
    s = 256 / min(h, w)
    x = cv2.resize(x, (max(224, round(w * s)), max(224, round(h * s))),
                   interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
    h, w = x.shape[:2]
    t, l = (h - 224) // 2, (w - 224) // 2
    x = (x[t:t + 224, l:l + 224].astype(np.float32) / 255.0 - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
    sess = _session(MODEL)
    p = sess.run(None, {sess.get_inputs()[0].name: x.transpose(2, 0, 1)[None].astype(np.float32)})[0][0]
    p = np.asarray(p, np.float64)
    if abs(p.sum() - 1) > 1e-3 or p.min() < 0:  # logits, not probabilities
        p = np.exp(p - p.max()); p /= p.sum()
    return p


def _side(e: np.ndarray) -> float:
    w, b, _ = _probe()
    return float(1.0 / (1.0 + np.exp(-(float(e @ w) + b))))


def sideways(img: np.ndarray) -> float:
    """Probability that the page lies on its side (turned 90 or 270). Judged on the page and on the page turned a
    quarter (whose answer must be the opposite), averaged: steadier than one look."""
    return (_side(D.embedding(img)) + 1.0 - _side(D.embedding(C.rotate90(img, 90)))) / 2.0


def estimate(img: np.ndarray) -> tuple[int, str, dict]:
    """(clockwise turn that makes the page upright, tier, info)."""
    p = pplcnet(img)
    side = sideways(img)
    angle, tier, why = decide(p, side)
    return angle, tier, {"method": "docorient_v1", "pplcnet": [round(float(x), 3) for x in p],
                         "sideways": round(side, 3), "model": _probe()[2], **why}


def decide(p: np.ndarray, side: float) -> tuple[int, str, dict]:
    """The decision from PP-LCNet's four probabilities and the sideways probability (also used by
    backend/models/train_docorient.py to score it)."""
    k_pp = int(np.argmax(p))
    axis = 1 if side >= 0.5 else 0  # 1: the page lies on its side
    if p[k_pp] >= PP_SURE and k_pp % 2 == axis:
        return (4 - k_pp) % 4 * 90, "high", {"decided_by": "pplcnet"}
    a, b = (1, 3) if axis else (0, 2)
    share_b = p[b] / max(p[a] + p[b], 1e-9)
    if axis:  # sideways: one of the two quarter turns, PP-LCNet's preference between them
        k = b if share_b >= 0.5 else a
    else:  # upright or upside down: as taken unless PP-LCNet is very sure it is upside down
        k = 2 if share_b >= FLIP_SURE else 0
    conflict = p[k_pp] >= PP_SURE and k_pp % 2 != axis
    tier = "low" if conflict else ("high" if abs(side - 0.5) >= AXIS_CLEAR else "medium")
    return (4 - k) % 4 * 90, tier, {"decided_by": "sideways_classifier", "conflict": bool(conflict)}


def version() -> str:
    return _probe()[2]
