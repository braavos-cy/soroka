"""Document or not: the probability that a photo shows a document (acceptance, §4).

An image encoder (OpenCLIP ViT-B/32, int8 ONNX: backend/models/export_docclass.py) turns the photo into 512
numbers describing what it shows; a logistic regression on those numbers (docclass.json, trained on labelled
photos: passports and their empty pages, certificates, forms, receipts, e-document screenshots against people,
food, scenes, memes, website and app screenshots, photos of labels and signs) gives the probability. It judges the
picture as a whole, so an empty form or passport page counts as a document although it holds almost no text.

The preprocessing is the encoder's own (CLIP): shortest side to 224 px (bicubic), centre crop, CLIP mean / std.
"""
import functools
import json
import os

import cv2
import numpy as np
from PIL import Image

from .pagemodel import MODELS_DIR, _session

MODEL = "docclass_int8.onnx"
PROBE = os.path.join(os.path.dirname(__file__), "docclass.json")
SIZE = 224
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], np.float32)


def available() -> bool:
    return os.path.exists(os.path.join(MODELS_DIR, MODEL)) and os.path.exists(PROBE)


@functools.lru_cache(maxsize=1)
def _probe() -> tuple[np.ndarray, float, str]:
    d = json.load(open(PROBE, encoding="utf-8"))
    return np.array(d["weights"], np.float32), float(d["bias"]), d["version"]


def pixels(img: np.ndarray) -> np.ndarray:
    """1x3x224x224 input from a BGR (or grey) image, as torchvision's Resize(224) + CenterCrop(224) on a PIL image."""
    rgb = cv2.cvtColor(img, cv2.COLOR_GRAY2RGB if img.ndim == 2 else cv2.COLOR_BGR2RGB)
    h, w = rgb.shape[:2]
    if w <= h:
        nw, nh = SIZE, int(SIZE * h / w)
    else:
        nw, nh = int(SIZE * w / h), SIZE
    pil = Image.fromarray(rgb).resize((nw, nh), Image.BICUBIC)
    top, left = int(round((nh - SIZE) / 2.0)), int(round((nw - SIZE) / 2.0))
    x = np.asarray(pil.crop((left, top, left + SIZE, top + SIZE)), np.float32) / 255.0
    return ((x - MEAN) / STD).transpose(2, 0, 1)[None].astype(np.float32)


def embedding(img: np.ndarray) -> np.ndarray:
    e = _session(MODEL).run(None, {"pixels": pixels(img)})[0][0]
    return e / max(float(np.linalg.norm(e)), 1e-9)


def probability(img: np.ndarray) -> float:
    """How likely the photo is a document, 0..1."""
    w, b, _ = _probe()
    return float(1.0 / (1.0 + np.exp(-(float(embedding(img) @ w) + b))))


def version() -> str:
    return _probe()[2]
