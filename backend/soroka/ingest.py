"""Common ingestion (requirements §3.1): every incoming item becomes an ingest_event + documents."""
import contextlib
import hashlib
import io
import os
import re
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import BinaryIO
from urllib.parse import unquote

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DB

from . import models as m
from . import reactions
from .db import lock_originals
from .formats import MAX_FILE_SIZE, sniff
from .jobs import enqueue_document
from .storage import storage

BOT_PLATFORMS = m.BOT_PLATFORMS
MAX_ZIP_FILES = 20000
# the zip's list of files (its central directory), read whole by zipfile before the first file: a zip of a million
# empty files took 0.75 GB of the API's memory and 20 s, before MAX_ZIP_FILES was applied
MAX_ZIP_DIRECTORY = 20 * 1024 ** 2
MAX_ZIP_TOTAL = 1024 ** 3  # unpacked size of one zip
CHUNK = 1 << 20
# what reading a damaged zip entry raises (bad CRC, broken deflate stream, a compression zipfile cannot read)
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError)
_PCT = re.compile(r"%[0-9A-Fa-f]{2}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def decode_name(name: str) -> str:
    """Undo URL-encoding some senders apply to file names ("%D0%96%20N%C2%BA" -> "Ж Nº"). Control characters are
    dropped: a NUL ("%00") failed the database insert after the file was written (a 500, the file lost)."""
    name = (name or "").strip()
    if _PCT.search(name):
        try:
            dec = unquote(name, errors="strict")
            if dec and "\ufffd" not in dec:
                name = dec
        except UnicodeDecodeError:
            pass
    return _CONTROL.sub("", name).strip()


def with_extension(title: str, filename: str) -> str:
    """Make sure a default title shows the file's extension ("Contract" + "x.pdf" -> "Contract.pdf")."""
    ext = os.path.splitext(filename)[1]
    if ext and not title.lower().endswith(ext.lower()):
        title = title.rstrip(". ") + ext
    return title


class InFile:
    """A received file, read only when needed and a piece at a time: its bytes (small files, tests), a file on disk
    (a finished upload session, the import directory), an open upload (spooled to disk by the web server) or an
    entry of a zip. Files used to be held whole in memory, a zip with everything unpacked from it (up to 1 GB): a
    few large uploads at once could take the API's whole memory."""

    def __init__(self, filename: str, data: bytes | None = None, too_large: bool = False, path: str | None = None,
                 fileobj: BinaryIO | None = None, zip_entry: tuple[zipfile.ZipFile, zipfile.ZipInfo] | None = None):
        self.filename, self.data, self.path, self.fileobj, self.zip_entry = filename, data, path, fileobj, zip_entry
        self.too_large = too_large  # over MAX_FILE_SIZE: refused without its bytes ever being read
        self._sha: str | None = None

    def size(self) -> int:
        if self.data is not None:
            return len(self.data)
        if self.path is not None:
            return os.path.getsize(self.path)
        if self.zip_entry is not None:
            return self.zip_entry[1].file_size
        if self.fileobj is not None:
            self.fileobj.seek(0, os.SEEK_END)
            return self.fileobj.tell()
        return 0

    def chunks(self, size: int = CHUNK) -> Iterator[bytes]:
        if self.data is not None:
            yield from (self.data[i:i + size] for i in range(0, len(self.data), size))
        elif self.path is not None:
            with open(self.path, "rb") as fh:
                while c := fh.read(size):
                    yield c
        elif self.fileobj is not None:
            self.fileobj.seek(0)
            while c := self.fileobj.read(size):
                yield c
        elif self.zip_entry is not None:
            z, info = self.zip_entry
            with z.open(info) as fh:
                while c := fh.read(size):
                    yield c

    def head(self) -> bytes:
        """The first bytes, enough to tell the file type (formats.sniff)."""
        if self.data is not None:
            return self.data[:1024]
        g = self.chunks(1024)
        try:
            return next(g, b"")
        finally:
            g.close()

    def sha(self) -> str:
        if self._sha is None:
            h = hashlib.sha256()
            for c in self.chunks():
                h.update(c)
            self._sha = h.hexdigest()
        return self._sha

    def zip_source(self, stack: contextlib.ExitStack) -> bytes | BinaryIO:
        """What zipfile can read this file from (seekable)."""
        if self.data is not None:
            return self.data
        if self.path is not None:
            return stack.enter_context(open(self.path, "rb"))
        return self.fileobj


@dataclass
class IngestMeta:
    platform: str = "upload"
    chat_id: str = ""
    chat_name: str = ""
    message_id: str = ""
    message_link: str = ""
    sender_id: str = ""
    sender_name: str = ""
    sender_phone: str = ""
    sender_username: str = ""
    sender_email: str = ""
    sent_at: datetime | None = None
    location: dict | None = None
    forwarded: bool = False
    forward_info: dict | None = None
    caption: str = ""
    reply_to: dict | None = None
    context: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)
    forced: bool = False
    force_reason: str = ""  # mention_caption | mention_reply | private_forward
    # destination (uploads / extension); bots use chat registration
    folder_id: int | None = None
    tag_ids: list[int] = field(default_factory=list)
    combine: bool = False  # one document from all files
    priority: str = "high"
    title: str = ""


class IngestRejected(Exception):
    pass


def _resolve_destination(db: DB, meta: IngestMeta) -> tuple[int | None, list[int]]:
    folder_id, tag_ids = meta.folder_id, list(meta.tag_ids)
    if meta.platform in BOT_PLATFORMS:
        reg = db.query(m.RegisteredChat).filter_by(platform=meta.platform, chat_id=meta.chat_id, active=True).first()
        # private chats too: a person's chat with the bot counts only once activated with the secret word
        if reg is None:
            raise IngestRejected("chat_not_registered")
        if reg.mode == "override" and not meta.forced:
            raise IngestRejected("override_only_chat")
        folder_id = reg.folder_id or folder_id
        tag_ids = list(reg.tag_ids or []) + tag_ids
    if folder_id is not None and db.get(m.Folder, folder_id) is None:
        folder_id = None  # no folder
    valid_tags = {t for (t,) in db.query(m.Tag.id).filter(m.Tag.id.in_(tag_ids or [-1])).all()}
    return folder_id, [t for t in dict.fromkeys(tag_ids) if t in valid_tags]


def ensure_folder_path(db: DB, root_id: int | None, parts: list[str]) -> int | None:
    fid = root_id
    for name in parts:
        name = name.strip()[:300]
        if not name:
            continue
        f = db.query(m.Folder).filter_by(parent_id=fid, name=name).first()
        if f is None:
            try:
                with db.begin_nested():  # another ingest may create the same folder at this moment
                    f = m.Folder(parent_id=fid, name=name)
                    db.add(f)
            except IntegrityError:
                f = db.query(m.Folder).filter_by(parent_id=fid, name=name).one()
        fid = f.id
    return fid


def expand_zip(src: bytes | BinaryIO, stack: contextlib.ExitStack | None = None
               ) -> tuple[list[tuple[list[str], InFile]], list[dict]]:
    """Files in a zip with their folder path (read from the zip when stored, nothing is unpacked here), and the
    entries left out (over the size limits). Sizes are taken from the zip's directory (zipfile never returns more
    than an entry's stated size), so a zip bomb is refused without inflating it. The zip stays open until `stack`
    closes."""
    out, skipped, total = [], [], 0
    if isinstance(src, bytes):
        src = io.BytesIO(src)
    _check_zip_directory(src)
    z = zipfile.ZipFile(src)
    if stack is not None:
        stack.callback(z.close)
    infos = [i for i in z.infolist() if not i.is_dir()][:MAX_ZIP_FILES]
    for i in infos:
        name = i.filename
        try:  # zip files from Windows often use cp866 for Cyrillic names
            if not (i.flag_bits & 0x800):
                name = i.filename.encode("cp437").decode("cp866")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        # "." and ".." are no folders: they became folders named "..", and "../" in the names of exported zips
        parts = [p for p in (_CONTROL.sub("", p).strip() for p in name.replace("\\", "/").split("/"))
                 if p and p not in (".", "..")]
        if not parts or parts[-1].startswith(".") or "__MACOSX" in parts:
            continue
        if i.flag_bits & 0x1:  # password-protected: cannot be read (zipfile raised RuntimeError: a 500)
            skipped.append({"filename": parts[-1], "reason": "unsupported_type"})
            continue
        if i.file_size > MAX_FILE_SIZE or total + i.file_size > MAX_ZIP_TOTAL:
            skipped.append({"filename": parts[-1], "reason": "file_too_large"})
            continue
        total += i.file_size
        out.append((parts[:-1], InFile(parts[-1], zip_entry=(z, i))))
    return out, skipped


class ZipTooLarge(Exception):
    pass


def _check_zip_directory(fp: BinaryIO) -> None:
    """Refuse a zip listing more files than MAX_ZIP_FILES (or a list larger than MAX_ZIP_DIRECTORY) before zipfile
    reads that list: only the end record, a few bytes at the end of the file, is read here."""
    end = zipfile._EndRecData(fp)  # what ZipFile reads first (None: not a zip; ZipFile says so)
    fp.seek(0)
    if end and (end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ZIP_FILES or end[zipfile._ECD_SIZE] > MAX_ZIP_DIRECTORY):
        raise ZipTooLarge


def ingest(db: DB, meta: IngestMeta, files: list[InFile], uploaded_by: int | None = None,
           preserve_zip_structure: bool = True) -> dict:
    folder_id, tag_ids = _resolve_destination(db, meta)
    ev = m.IngestEvent(
        platform=meta.platform, chat_id=meta.chat_id, chat_name=meta.chat_name, message_id=meta.message_id,
        message_link=meta.message_link, sender_id=meta.sender_id, sender_name=meta.sender_name,
        sender_phone=meta.sender_phone, sender_username=meta.sender_username, sender_email=meta.sender_email,
        uploaded_by=uploaded_by, sent_at=meta.sent_at, location=meta.location, forwarded=meta.forwarded,
        forward_info=meta.forward_info, caption=meta.caption, reply_to=meta.reply_to, context=meta.context,
        extra=meta.extra, forced=meta.forced, force_reason=meta.force_reason)
    db.add(ev)
    db.flush()

    with contextlib.ExitStack() as stack:  # zips stay open until their files are stored
        created, duplicates, skipped = _store_files(db, meta, ev, files, folder_id, tag_ids, preserve_zip_structure,
                                                    stack)
    if skipped and not created and not duplicates:
        # nothing usable at all: refuse the request (nothing was stored; the caller's session rolls back the event)
        db.rollback()
        raise IngestRejected(skipped[0]["reason"])
    if duplicates and not created:
        reactions.queue(db, ev, reactions.SAVED)  # already stored: same answer to the sender as a fresh save
    ev_id = ev.id
    if not created and meta.platform not in BOT_PLATFORMS:
        # only files already stored: no event. It kept the uploader, caption and the like with no document to show
        # or purge them (a bot's event stays a while for its reaction and context: purge_empty_events)
        db.delete(ev)
        ev_id = None
    db.commit()
    for d in created:
        enqueue_document(d, meta.priority)
    return {"ingest_event_id": ev_id, "document_ids": created, "duplicates": duplicates, "skipped": skipped}


def _store_files(db: DB, meta: IngestMeta, ev: m.IngestEvent, files: list[InFile], folder_id: int | None,
                 tag_ids: list[int], preserve_zip_structure: bool, stack: contextlib.ExitStack
                 ) -> tuple[list[int], list[dict], list[dict]]:
    """Stores the files (zips unpacked into their folders) and makes their documents: (document ids, duplicates,
    skipped files)."""
    # expand zips into (folder, file) groups
    groups: dict[int | None, list[InFile]] = {}
    skipped: list[dict] = []
    for f in files:
        if f.too_large or f.size() > MAX_FILE_SIZE:  # a zip too: it is not unpacked
            skipped.append({"filename": f.filename, "reason": "file_too_large"})
            continue
        kind, _ = sniff(f.filename, f.head())
        if kind == "zip":
            try:
                inner_files, too_large = expand_zip(f.zip_source(stack), stack)
            except ZipTooLarge:
                skipped.append({"filename": f.filename, "reason": "file_too_large"})
                continue
            except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError):  # damaged
                skipped.append({"filename": f.filename, "reason": "unsupported_type"})
                continue
            skipped += too_large
            for parts, inner in inner_files:
                fid = ensure_folder_path(db, folder_id, parts) if preserve_zip_structure else folder_id
                groups.setdefault(fid, []).append(inner)
        else:
            groups.setdefault(folder_id, []).append(f)

    # every file's content hash (read a piece at a time; a damaged zip entry is left out here), then the contents
    # about to be stored are locked against a purge of the same contents (see lock_originals)
    for fid, flist in groups.items():
        readable = []
        for f in flist:
            try:
                f.sha()
            except _ZIP_ERRORS:
                skipped.append({"filename": f.filename, "reason": "unsupported_type"})
                continue
            readable.append(f)
        groups[fid] = readable
    lock_originals(db, (f.sha() for fl in groups.values() for f in fl))
    created, duplicates = [], []
    seen_sha: set[str] = set()
    for fid, flist in groups.items():
        stored: list[m.FileOriginal] = []
        for f in flist:
            kind, mime = sniff(f.filename, f.head())
            if kind in ("unsupported", "zip"):
                skipped.append({"filename": f.filename, "reason": "unsupported_type"})
                continue
            # decoded first: "..%2F..%2Fx" is "../../x", a name with folders in it
            filename = os.path.basename(decode_name(f.filename).replace("\\", "/"))[:500] or "file"
            sha = f.sha()
            dup = _find_duplicate(db, sha)
            if (dup is not None or sha in seen_sha) and not meta.combine:
                # already stored (the blob too: same content, same key): no file row that nothing would ever use
                # (it also kept the blob from being deleted with the document it duplicates)
                duplicates.append({"filename": filename, "document_id": dup})
                continue
            key = storage().put_original_chunks(f.chunks(), sha)
            seen_sha.add(sha)
            fo = m.FileOriginal(ingest_event_id=ev.id, blob_key=key, sha256=sha, mime=mime, filename=filename,
                                size=f.size())
            db.add(fo)
            db.flush()
            stored.append(fo)
        batches = [stored] if (meta.combine and stored) else [[s] for s in stored]
        for batch in batches:
            title = decode_name(meta.title) or batch[0].filename
            if meta.platform in BOT_PLATFORMS and not meta.title and batch[0].filename.startswith(("IMG", "image")):
                title = (meta.caption or "").strip()[:120] or title
            title = with_extension(title, batch[0].filename)
            doc = m.Document(title=title[:500], folder_id=fid, ingest_event_id=ev.id, source_platform=meta.platform,
                             received_at=ev.ingested_at, document_date=meta.sent_at,
                             source_file_ids=[b.id for b in batch], queue=meta.priority)
            db.add(doc)
            db.flush()
            for t in tag_ids:
                db.add(m.DocumentTag(document_id=doc.id, tag_id=t))
            created.append(doc.id)
    return created, duplicates, skipped


def _find_duplicate(db: DB, sha: str) -> int | None:
    row = db.execute(text(
        "SELECT d.id FROM document d JOIN file_original f ON f.sha256 = :sha "
        "AND d.source_file_ids @> jsonb_build_array(f.id) "
        "WHERE d.trashed_at IS NULL AND d.status NOT IN ('rejected', 'infected') LIMIT 1"), {"sha": sha}).first()
    return row[0] if row else None
