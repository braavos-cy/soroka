"""Where the page is in a picture: two models look at it four times each, and the crop is what they agree on.

MobileSAM (pagemodel: a mask grown from the page's text) and DocAligner (the 4 corners of a page) see the picture
upright and turned by 90, 180 and 270 degrees: neither is indifferent to the turn, and their mistakes differ from
turn to turn, while the right page comes back again and again. Of the 8 answers, those covering the same area (IoU
>= SAME) form groups; the largest group is the page.

- At least NEED answers in it: cropped automatically. Fewer: the group's crop is only suggested, the page is marked
  "needs review".
- Half a passport: every answer can agree on the photo page of an open passport, or on one page of a spread. When one
  answer is a clean shape about twice as large around the chosen page, the page is marked "needs review" too.

DocAligner looks for a page with something around it: on a page filling the picture it finds no corners, or wrong
ones. It gets the picture with a black border; where it still finds nothing, the picture with stretched contrast, then
a thin border. MobileSAM works best without one.

DocAligner is quick (0.2 s a turn on one core), MobileSAM is not (2 s): it stops after the turn from which every
answer so far agrees, NEED or more of them. On the test pictures that gave the same verdicts as all 8 answers with
half the MobileSAM runs. A photographed page with bent edges gets all 4 turns: its outline is what is cropped.

Measured on 150 pictures (passports, scans, photos, turned and badly lit pages): 107 cropped right, 2 wrong, 41 to
review (docs/pipeline-quality-log.md, 2026-12-23).
"""
import cv2
import numpy as np

from . import cv as C
from . import pagemodel as PM

ROTATIONS = (0, 90, 180, 270)
SAME = 0.9  # overlap (IoU) from which two answers are the same page
NEED = 5  # answers of 8 that must agree for an automatic crop
SIDE = 1000  # the models get the picture with this longest side
VOTE_SIDE = 400  # the answers are compared at this size
HEAT = 0.3  # DocAligner: how sure a corner must be
# DocAligner's tries on a turn, until one finds a page: (contrast stretched, border as a share of the longest side)
TRIES = ((False, 0.2), (True, 0.2), (False, 0.05))
HALF_AREA, HALF_HOLDS, HALF_SOLID = (1.6, 2.6), 0.95, 0.9  # an answer that makes the chosen page look like a half


def available() -> bool:
    return PM.available() and PM.has_model("docaligner.onnx")


def _stretched(img: np.ndarray) -> np.ndarray:
    lo, hi = np.percentile(img, [0.5, 99.5])
    return ((img.astype(np.float32) - lo) * 255 / max(1.0, hi - lo)).clip(0, 255).astype(np.uint8)


def _corners(img: np.ndarray, rot: int, border: float) -> np.ndarray | None:
    """The page's 4 corners (in img's pixels, may lie a little outside it) DocAligner finds with the picture turned
    clockwise by `rot`, or None when it is unsure of any of them."""
    h, w = img.shape[:2]
    d = round(border * max(h, w))
    q = cv2.copyMakeBorder(img, d, d, d, d, cv2.BORDER_CONSTANT, value=(0, 0, 0))
    if rot:
        q = cv2.rotate(q, PM.ROTATE[rot][0])
    H, W = q.shape[:2]
    x = cv2.resize(q, (256, 256)).transpose(2, 0, 1)[None].astype(np.float32) / 255
    s = PM._session("docaligner.onnx")
    heat = next(o for o in s.run(None, {s.get_inputs()[0].name: x}) if o.ndim == 4 and o.shape[1] == 4)[0]
    pts = []
    for a in heat:  # one map per corner: the middle of its largest warm spot
        a = cv2.resize(a, (1024, 1024))
        cnts, _ = cv2.findContours((a >= HEAT).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        m = cv2.moments(max(cnts, key=cv2.contourArea)) if cnts else {"m00": 0}
        if not m["m00"]:
            return None
        pts.append((m["m10"] / m["m00"] * W / 1024, m["m01"] / m["m00"] * H / 1024))
    # turned back upright, without the border (Bh, Bw: the bordered picture's size upright)
    Bh, Bw = h + 2 * d, w + 2 * d
    back = {0: lambda x, y: (x, y), 90: lambda x, y: (y, Bh - 1 - x), 180: lambda x, y: (Bw - 1 - x, Bh - 1 - y),
            270: lambda x, y: (Bw - 1 - y, x)}[rot]
    return np.array([back(*p) for p in pts], np.float32) - d


def _quad_mask(quad: np.ndarray, h: int, w: int) -> np.ndarray:
    m = np.zeros((h, w), np.uint8)
    cv2.fillPoly(m, [quad.round().astype(np.int32)], 1)
    return m


def groups(masks: dict) -> list[list]:
    """The answers' names in groups that cover the same area, largest first. The answer most others agree with
    starts a group (and comes first in it), then the same among those left."""
    names = list(masks)
    if not names:
        return []
    a = np.array([masks[k].ravel() for k in names], np.float32)
    inter, size = a @ a.T, a.sum(1)
    iou = inter / np.maximum(size[:, None] + size[None] - inter, 1)
    left, out = set(range(len(names))), []
    while left:
        near = {i: [j for j in sorted(left) if iou[i, j] >= SAME] for i in left}
        i = max(sorted(left), key=lambda i: (len(near[i]), sum(iou[i, j] for j in near[i])))
        g = [i] + [j for j in near[i] if j != i]
        out.append([names[j] for j in g])
        left -= set(g)
    return sorted(out, key=len, reverse=True)


def _solidity(m: np.ndarray) -> float:
    """Area over the area of its convex hull: near 1 for a page, low for a page with a spill to the side."""
    cnts, _ = cv2.findContours(m.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return float(m.sum()) / max(1.0, cv2.contourArea(cv2.convexHull(np.vstack(cnts))))


def half_of(chosen: np.ndarray, masks: dict) -> str | None:
    """The answer that makes the chosen page look like half of a larger one (an open passport), if any."""
    area = max(1, int(chosen.sum()))
    for k, m in masks.items():
        if (HALF_AREA[0] <= m.sum() / area <= HALF_AREA[1] and (m & chosen).sum() / area >= HALF_HOLDS
                and _solidity(m) >= HALF_SOLID):
            return k
    return None


def _outline(masks: list, s: float) -> list | None:
    """The page outline (polygon in the original's pixels) where most of these MobileSAM masks agree."""
    m = PM._clean(np.sum(masks, axis=0) * 2 > len(masks))
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not cnts:
        return None
    c = max(cnts, key=cv2.contourArea)
    poly = cv2.approxPolyDP(c, 0.0025 * cv2.arcLength(c, True), True).reshape(-1, 2).astype(np.float32) / s
    return [[round(float(x), 1), round(float(y), 1)] for x, y in poly] if len(poly) >= 4 else None


def bent(outline: list | None, area: float) -> bool:
    """Does the page have bent edges (a bound book, a curl)? An outline of nearly the whole picture has no page edges
    to follow."""
    return outline is not None and area <= 0.95 and PM.outline_bend(outline) >= PM.BEND_CURVED


def find_page(img: np.ndarray, scan: bool = False) -> dict:
    """The page both models agree on. `scan`: a flat scan, whose edges are not looked at for bends. Keys:
    quad: its 4 corners (DocAligner's when it is in the group, else those of MobileSAM's outline); None: nothing found
    outline: MobileSAM's outline of the same page (follows bent edges), None when no MobileSAM answer is in the group
    outline_votes: how many MobileSAM answers it is made of; area: the page's share of the picture
    agree: answers in the group; found: answers there are, at most 8 (fewer when it stopped early); sure: agreeing enough and not half a page
    half: the answer about twice as large that casts doubt, or None
    others: the other groups' crops, [(answers in the group, corners)], the larger page of `half` first
    votes: every answer: group number (0 = the chosen page), its share of the picture and DocAligner's try used."""
    H, W = img.shape[:2]
    small, s = C.downscale(img, SIDE)
    h, w = small.shape[:2]
    k = min(1.0, VOTE_SIDE / max(h, w))
    size = (max(1, round(w * k)), max(1, round(h * k)))
    masks, full, quads, tries = {}, {}, {}, {}

    def add(name: str, m: np.ndarray) -> None:
        v = cv2.resize(m.astype(np.uint8), size, interpolation=cv2.INTER_NEAREST) > 0
        if v.any():
            masks[name] = v

    contrast = None
    for rot in ROTATIONS:
        for n, (stretch, border) in enumerate(TRIES):
            if stretch and contrast is None:
                contrast = _stretched(small)
            q = _corners(contrast if stretch else small, rot, border)
            if q is not None:
                name = f"corners_{rot}"
                quads[name], tries[name] = q, n + 1
                add(name, _quad_mask(q, h, w))
                break
    for rot in ROTATIONS:
        turned = small if rot == 0 else cv2.rotate(small, PM.ROTATE[rot][0])
        m, _ = PM._outline_mask(turned, True)
        if m is None:
            continue
        full[f"sam_{rot}"] = m = m if rot == 0 else cv2.rotate(m, PM.ROTATE[rot][1])
        add(f"sam_{rot}", m)
        if len(masks) >= NEED and len(groups(masks)) == 1 and (scan or not bent(_outline([m], s), float(m.mean()))):
            break

    def corners_of(names: list) -> list | None:
        """The 4 corners a group stands for, in the original's pixels."""
        q = next((quads[n] / s for n in names if n in quads), None)
        if q is None:
            poly = _outline([full[names[0]]], s)
            q = PM.mask_corners(np.array(poly, np.float32)) if poly else None
        return None if q is None else C.order_quad(C.clamp_points(q, W, H)).round(1).tolist()

    gs = groups(masks)
    quad = corners_of(gs[0]) if gs else None
    if quad is None:
        return {"quad": None, "outline": None, "outline_votes": 0, "area": 0.0, "agree": 0, "found": len(masks),
                "sure": False, "half": None, "others": [], "votes": {}}
    best = gs[0]
    chosen = masks[next((n for n in best if n in quads), best[0])]
    half = half_of(chosen, masks)
    sams = [full[n].astype(bool) for n in best if n in full]
    others = sorted(gs[1:], key=lambda g: half not in g)  # the whole spread first, then by size (stable)
    votes = {n: {"group": i, "area": round(float(masks[n].mean()), 3), **({"try": tries[n]} if n in tries else {})}
             for i, g in enumerate(gs) for n in g}
    return {"quad": quad, "outline": _outline(sams, s) if sams else None, "outline_votes": len(sams),
            "area": round(float(chosen.mean()), 3), "agree": len(best), "found": len(masks),
            "sure": len(best) >= NEED and half is None, "half": half,
            "others": [(len(g), q) for g in others if (q := corners_of(g)) is not None], "votes": votes}
