"""Per-page recipe (§5.3.4): output = original + this JSON. Each editable stage has a value and a
`manual` flag; automatic re-runs never overwrite manual values."""
import copy
import math

# in processing order: a re-run from a stage redoes every stage after it (orientation before flattening: the
# flattening model expects an upright page)
STAGES = ["quality", "acceptance", "crop", "orientation", "dewarp", "deskew", "cleanup", "ocr", "layout",
          "consistency", "outputs"]
OCR_LANGS = ("rus", "eng", "ell")  # Tesseract models in the image (backend/Dockerfile)
EDITABLE = ["acceptance", "crop", "orientation", "dewarp", "deskew", "cleanup", "ocr"]

DEFAULT = {
    "acceptance": {"value": None, "manual": False},       # document | uncertain | non_document
    # mode "mask": page outline `polygon` (MobileSAM, editable), outside blacked out, cropped to its box;
    # mode "quad": 4 corners TL,TR,BR,BL straightened by perspective; mode "none": the whole photo.
    # Points in original px; switching mode keeps the other mode's points.
    "crop": {"quad": None, "polygon": None, "mode": None, "method": None, "manual": False},
    "orientation": {"angle": 0, "manual": False},          # clockwise degrees: 0/90/180/270
    # SyntheticDoc: model None (no flattening) | "low" | "high"; shading: divide out the page's lighting.
    # mesh: rows x cols control points (x, y in 0..1 of the cropped page) that map onto a flat grid: the model's
    # proposal (for the editor) or, with mesh_edited, a hand-edited mesh used instead of the model's map.
    "dewarp": {"model": None, "shading": False, "mesh": None, "mesh_edited": False, "manual": False},
    "deskew": {"angle": 0.0, "manual": False},             # degrees, positive = counter-clockwise
    "cleanup": {"mode": None, "strength": 1.0, "manual": False},  # color | gray | bw
    "ocr": {"langs": "rus+eng", "manual": False},
}


def default_recipe() -> dict:
    return copy.deepcopy(DEFAULT)


FLATTEN_MODELS = (None, "low", "high")


def normalize(data: dict | None) -> dict:
    out = default_recipe()
    for k, v in (data or {}).items():
        if k in out and isinstance(v, dict):
            out[k].update(v)
    d = out["dewarp"]
    if "enabled" in d:  # recipes from the UVDoc version: on -> high-res model; a hand-edited mesh stays in use
        on = bool(d.pop("enabled"))
        d.pop("method", None)
        d["model"] = "high" if on else None
        d["shading"] = on
        d["mesh_edited"] = bool(on and d.get("manual") and d.get("mesh"))
        if not d["mesh_edited"]:
            d["mesh"] = None
    return out


def add_version(db, page, data: dict, created_by: int | None = None, note: str = ""):
    """Store `data` as the page's next recipe version and make it the current one (flushed, not committed).

    The page row is locked until the commit, so two writers never take the same number (an edit and a page job
    finishing at the same moment did, and the edit failed). Callers that write anything else about the page first
    lock it first (lock_page): taken in different orders, the locks of two writers could deadlock."""
    from .. import models as m  # here: the rest of this module is plain data, used without a database too
    lock_page(db, page.id)
    last = db.query(m.Recipe.version).filter_by(page_id=page.id).order_by(m.Recipe.version.desc()).first()
    r = m.Recipe(page_id=page.id, version=last[0] + 1 if last else 1, data=data, created_by=created_by, note=note)
    db.add(r)
    db.flush()
    page.current_recipe_id = r.id
    return r


def lock_page(db, page_id: int) -> None:
    """Lock a page's row until the transaction ends (see add_version)."""
    from sqlalchemy import text
    db.execute(text("SELECT id FROM page WHERE id = :i FOR UPDATE"), {"i": page_id})


def without_edits(data: dict | None) -> dict | None:
    """The recipe with every step set by hand back to automatic, or None when there is none. The decision whether the
    page is a document stays: it is not a correction of the picture, and pages left out by hand would come back."""
    r = normalize(data)
    edited = [s for s in EDITABLE if s != "acceptance" and r[s]["manual"]]
    if not edited:
        return None
    r.update({s: copy.deepcopy(DEFAULT[s]) for s in edited})
    return r


def stage_index(stage: str) -> int:
    return STAGES.index(stage) if stage in STAGES else 0


def _num(x, code: str) -> float:
    """A finite number from an edit, else ValueError(code): a null, a string or a list there was a TypeError (a 500),
    and NaN / infinity reached OpenCV and failed the page."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise ValueError(code) from None
    if not math.isfinite(v):
        raise ValueError(code)
    return v


def _points(pts, code: str, lo: int, hi: int) -> list[list[float]]:
    if not (isinstance(pts, list) and lo <= len(pts) <= hi and all(isinstance(p, list) and len(p) == 2 for p in pts)):
        raise ValueError(code)
    return [[_num(x, code), _num(y, code)] for x, y in pts]


def _inside(pts: list[list[float]], size: tuple[int, int] | None) -> list[list[float]]:
    """Crop points moved into the picture (`size`: its width, height; None or 0 = not known, left as they are)."""
    if not size or not all(size):
        return pts
    w, h = size
    return [[max(0.0, min(w - 1.0, x)), max(0.0, min(h - 1.0, y))] for x, y in pts]


def apply_edit(recipe: dict, stage: str, value: dict | None, reset: bool = False,
               size: tuple[int, int] | None = None) -> dict:
    """Return a new recipe with a user edit. reset=True returns the stage to automatic. A value it cannot use raises
    ValueError with the error code. size: the page picture's width and height; crop points are kept inside it."""
    r = normalize(recipe)
    if stage not in EDITABLE:
        raise ValueError("stage_not_editable")
    if reset:
        r[stage] = copy.deepcopy(DEFAULT[stage])
        return r
    if value is not None and not isinstance(value, dict):
        raise ValueError("bad_value")
    v = dict(value or {})
    if stage == "orientation":
        a = _num(v.get("angle", 0), "bad_angle")
        if a != int(a) or int(a) % 360 not in (0, 90, 180, 270):
            raise ValueError("bad_angle")
        v["angle"] = int(a) % 360
    if stage == "deskew":
        v["angle"] = max(-15.0, min(15.0, _num(v.get("angle", 0), "bad_angle")))
    if stage == "cleanup":
        if v.get("mode") not in ("color", "gray", "bw"):
            raise ValueError("bad_mode")
        v["strength"] = max(0.0, min(1.0, _num(v.get("strength", 1.0), "bad_strength")))
    if stage == "crop":
        if v.get("mode") == "none":  # no crop: the whole photo (points of the other modes are kept)
            v = {"mode": "none"}
        elif v.get("mode") == "mask" and v.get("polygon") is None:  # back to the stored outline
            if not r["crop"].get("polygon"):
                raise ValueError("no_outline")
            v = {"mode": "mask"}
        elif v.get("mode") == "quad" and v.get("quad") is None:  # back to the stored 4 corners
            if not r["crop"].get("quad"):
                raise ValueError("bad_quad")
            v = {"mode": "quad"}
        elif v.get("polygon") is not None:  # page outline
            v = {"polygon": _inside(_points(v["polygon"], "bad_polygon", 4, 400), size), "mode": "mask"}
        else:
            v = {"quad": _inside(_points(v.get("quad"), "bad_quad", 4, 4), size), "mode": "quad"}
        v["method"] = "manual"
    if stage == "dewarp":
        cur = r["dewarp"]
        if "enabled" in v and "model" not in v:  # older clients: on / off
            v["model"] = "high" if v["enabled"] else None
        model = v.get("model", cur.get("model"))
        if model not in FLATTEN_MODELS:
            raise ValueError("bad_model")
        out = {"model": model, "shading": bool(v.get("shading", cur.get("shading", False)))}
        mesh = v.get("mesh")
        if "mesh" in v and mesh is None:  # back to the model's map
            out.update({"mesh": None, "mesh_edited": False})
        elif mesh is not None:
            if not (isinstance(mesh, list) and 2 <= len(mesh) <= 60 and isinstance(mesh[0], list)
                    and all(isinstance(row, list) and len(row) == len(mesh[0]) for row in mesh)):
                raise ValueError("bad_mesh")
            rows = [_points(row, "bad_mesh", 2, 60) for row in mesh]
            if not all(-0.5 <= c <= 1.5 for row in rows for p in row for c in p):
                raise ValueError("bad_mesh")
            out.update({"mesh": [[[round(x, 5), round(y, 5)] for x, y in row] for row in rows], "mesh_edited": True})
        v = out
    if stage == "ocr":
        langs = "+".join(x for x in str(v.get("langs", "rus+eng")).split("+") if x in OCR_LANGS)
        v["langs"] = langs or "rus+eng"
    if stage == "acceptance" and v.get("value") not in ("document", "non_document"):
        raise ValueError("bad_value")
    r[stage].update(v)
    r[stage]["manual"] = True
    return r
