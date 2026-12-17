"""Admin-editable system settings stored in the DB (defaults here)."""
from typing import Any

from sqlalchemy.orm import Session as DB

from . import models as m

DEFAULTS: dict[str, Any] = {
    "require_2fa": True,
    "trash_days": 30,
    "rejected_days": 10,
    "rejected_min_days": 3,
    "rejected_max_mb": 2048,
    "min_free_disk_mb": 5120,
    "lockout_attempts": 5,
    "lockout_minutes": 15,
    # the 2FA code is asked only when a sign-in looks unusual (soroka/devices.py): off asks it every time
    "remember_devices": True,
    "trusted_device_days": 30,  # ... and again in a trusted browser once this long has passed since it was entered
    "tag_max_length": 40,  # whole tag name incl. spaces and "parent/child" path
    "chat_reactions": True,  # bots react to messages: saved / rejected (per-chat switch: registered_chat.reactions)
    # pipeline thresholds (fusion weights live in pipeline config; these are the user-facing ones)
    "accept_doc_threshold": 0.55,
    "accept_reject_threshold": 0.30,
    # handwriting reader (pipeline/handwriting.py): lines Tesseract read badly are read again in these hours
    # (Cyprus time, from-to, may span midnight), handwriting first
    "handwriting_reading": True,
    "handwriting_from_hour": 1,
    "handwriting_to_hour": 7,
}


# allowed ranges for numeric settings (values outside are clamped): e.g. lockout_attempts 0 locked an account on
# its first wrong password, trash_days 0 emptied the trash every hour
LIMITS: dict[str, tuple[float, float]] = {
    "tag_max_length": (1, 300), "trash_days": (1, 3650), "rejected_days": (1, 3650), "rejected_min_days": (0, 3650),
    "rejected_max_mb": (0, 10_000_000), "min_free_disk_mb": (0, 10_000_000), "lockout_attempts": (1, 100),
    "lockout_minutes": (1, 1440), "accept_doc_threshold": (0.0, 1.0), "accept_reject_threshold": (0.0, 1.0),
    "handwriting_from_hour": (0, 23), "handwriting_to_hour": (0, 24), "trusted_device_days": (1, 365),
}


def private_code_key(platform: str) -> str:
    """Setting holding the secret word that activates a person's private chat with the bot. Kept out of DEFAULTS:
    it is a secret (not on the generic settings page, not in the settings-change audit) and edited on the connector."""
    return f"{platform}_private_code"


def private_code(db: DB, platform: str) -> str:
    row = db.get(m.Setting, private_code_key(platform))
    return str(row.value or "") if row is not None else ""


def normalize_code(s: str) -> str:
    """Comparison form of a secret word: case, surrounding and repeated spaces do not matter."""
    return " ".join((s or "").split()).casefold()


def get(db: DB, key: str) -> Any:
    row = db.get(m.Setting, key)
    return row.value if row is not None else DEFAULTS.get(key)


def all_settings(db: DB) -> dict[str, Any]:
    """The admin-editable settings. Only those in DEFAULTS: the table also holds secrets (the private chat codes,
    see private_code_key), which must not show on the settings page or in its audit entries."""
    out = dict(DEFAULTS)
    for row in db.query(m.Setting).filter(m.Setting.key.in_(list(DEFAULTS))).all():
        out[row.key] = row.value
    return out


def set_many(db: DB, values: dict[str, Any]) -> None:
    for k, v in values.items():
        if k not in DEFAULTS:
            continue
        typ = type(DEFAULTS[k])
        try:
            if typ is bool:
                if isinstance(v, str):  # bool("false") is True
                    v = v.strip().lower() in ("1", "true", "yes", "on")
                v = bool(v)
            else:
                v = typ(v)
        except (TypeError, ValueError):
            raise ValueError(f"bad_setting:{k}") from None
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = max(lo, min(hi, v))
        row = db.get(m.Setting, k)
        if row is None:
            db.add(m.Setting(key=k, value=v))
        else:
            row.value = v
