"""Resumable uploads: the UI sends a file in chunks to an upload session, can pause (stop sending) and resume
(ask how much arrived, continue from there) or cancel (delete the session), then hands the finished session ids
to /api/ingest instead of attaching the files. Sessions live under DATA_DIR/uploads; the scheduler removes
abandoned ones (see cleanup_stale)."""
import fcntl
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from ..config import settings
from ..deps import Principal, ingest_principal
from ..formats import MAX_FILE_SIZE, accepted_name

router = APIRouter(prefix="/api/uploads", tags=["ingest"])

MAX_CHUNK = 16 * 1024 ** 2
STALE_SECONDS = 48 * 3600
MAX_PENDING_BYTES = 20 * 1024 ** 3  # not yet received, over all unfinished uploads of one user / token
MIN_FREE_BYTES = 2 * 1024 ** 3  # an upload is not started when it would leave less free disk than this
_ID = re.compile(r"^[0-9a-f]{32}$")


def _dir() -> Path:
    d = Path(settings().data_dir) / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _owner(p: Principal) -> str:
    if p.user_id is not None:
        return f"user:{p.user_id}"
    if p.token is not None:
        return f"token:{p.token.id}"
    return "connector"


def _load(upload_id: str, p: Principal) -> tuple[dict, Path]:
    if not _ID.match(upload_id):
        raise HTTPException(404)
    meta_path = _dir() / f"{upload_id}.json"
    try:
        meta = json.loads(meta_path.read_text())
    except (OSError, ValueError):
        raise HTTPException(404, "upload_not_found") from None
    if meta["owner"] != _owner(p):
        raise HTTPException(404, "upload_not_found")
    return meta, _dir() / f"{upload_id}.part"


def _received(part: Path) -> int:
    try:
        return part.stat().st_size
    except OSError:
        return 0


class CreateIn(BaseModel):
    filename: str
    size: int


@router.post("")
def create(body: CreateIn, p: Principal = Depends(ingest_principal)):
    # refused before a byte is sent: types the pipeline cannot handle yet, and files over the size limit
    if not accepted_name(body.filename):
        raise HTTPException(415, "unsupported_type")
    if body.size < 0 or body.size > MAX_FILE_SIZE:
        raise HTTPException(413, "file_too_large")
    owner = _owner(p)
    # announced sizes of this owner's unfinished uploads: abandoned ones hold their space for STALE_SECONDS, so
    # without a cap a loop of create calls could fill the disk
    pending = 0
    for meta in _dir().glob("*.json"):
        try:
            info = json.loads(meta.read_text())
        except (OSError, ValueError):
            continue
        if info.get("owner") == owner:
            pending += max(0, int(info.get("size", 0)) - _received(meta.with_suffix(".part")))
    if pending + body.size > MAX_PENDING_BYTES:
        raise HTTPException(413, "too_many_uploads")
    if shutil.disk_usage(_dir()).free - body.size < MIN_FREE_BYTES:
        raise HTTPException(507, "disk_full")
    upload_id = secrets.token_hex(16)
    (_dir() / f"{upload_id}.part").touch()
    (_dir() / f"{upload_id}.json").write_text(json.dumps(
        {"owner": owner, "filename": body.filename[:500] or "file", "size": body.size, "created": time.time()}))
    return {"id": upload_id, "received": 0, "size": body.size}


@router.get("/{upload_id}")
def status(upload_id: str, p: Principal = Depends(ingest_principal)):
    meta, part = _load(upload_id, p)
    return {"id": upload_id, "received": _received(part), "size": meta["size"]}


@router.put("/{upload_id}")
async def put_chunk(upload_id: str, offset: int, request: Request, p: Principal = Depends(ingest_principal)):
    """Append a chunk at `offset`. A chunk for the wrong offset (e.g. a retry after a dropped connection)
    is refused with 409 and the current size, so the client continues from there."""
    meta, part = _load(upload_id, p)
    data = bytearray()
    async for piece in request.stream():  # read up to the limit, not a body of any size into memory first
        data += piece
        if len(data) > MAX_CHUNK:
            raise HTTPException(413, "chunk_too_large")
    # disk write off the event loop (workers keep the disk busy)
    received = await run_in_threadpool(_append, part, offset, bytes(data), meta["size"])
    return {"received": received, "size": meta["size"]}


def _append(part: Path, offset: int, data: bytes, size: int) -> int:
    """Offset check and write under a lock on the file: a retry arriving while the first attempt is still being
    written appended the same bytes twice (the upload then never completed)."""
    with open(part, "ab") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # released when the file is closed
        have = os.fstat(f.fileno()).st_size
        if offset != have:
            raise HTTPException(409, {"code": "offset_mismatch", "received": have})
        if have + len(data) > size:
            raise HTTPException(400, "more_than_announced")
        f.write(data)
        return have + len(data)


@router.delete("/{upload_id}")
def cancel(upload_id: str, p: Principal = Depends(ingest_principal)):
    _load(upload_id, p)
    discard(upload_id)
    return {"ok": True}


def discard(upload_id: str) -> None:
    for ext in (".part", ".json"):
        (_dir() / f"{upload_id}{ext}").unlink(missing_ok=True)


def take(upload_id: str, p: Principal) -> tuple[str, Path]:
    """(filename, file on disk) of a complete upload session, for /api/ingest (read from there while it is stored;
    the session is discarded afterwards)."""
    meta, part = _load(upload_id, p)
    if _received(part) != meta["size"]:
        raise HTTPException(409, "upload_incomplete")
    return meta["filename"], part


def cleanup_stale() -> int:
    """Remove sessions untouched for STALE_SECONDS (closed tab, abandoned pause)."""
    n = 0
    cutoff = time.time() - STALE_SECONDS
    for meta in _dir().glob("*.json"):
        part = meta.with_suffix(".part")
        last = max(meta.stat().st_mtime, part.stat().st_mtime if part.exists() else 0)
        if last < cutoff:
            discard(meta.stem)
            n += 1
    return n
