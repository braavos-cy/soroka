"""Blob storage behind an interface (local filesystem now; S3/MinIO can implement the same methods)."""
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from .config import settings


class LocalStorage:
    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # root-only: the sandboxed LibreOffice (pipeline/sources.py) runs as another user and must not reach the
        # documents (files written before 5.4.19 are readable by every user: this closes the directory above them)
        try:
            self.root.chmod(0o700)
        except PermissionError:
            pass

    def path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents:
            raise ValueError("bad key")
        return p

    def put(self, key: str, data: bytes) -> str:
        p = self.path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        # a temporary file of its own: two writers of one key (the same file uploaded twice at once) shared one
        # "<key>.tmp", and the second rename failed (the first had already moved it)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        return key

    def get(self, key: str) -> bytes:
        return self.path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self.path(key).exists()

    def size(self, key: str) -> int:
        try:
            return self.path(key).stat().st_size
        except FileNotFoundError:
            return 0

    def delete(self, key: str | None) -> None:
        if not key:
            return
        try:
            self.path(key).unlink()
        except FileNotFoundError:
            pass

    def delete_prefix(self, prefix: str) -> None:
        shutil.rmtree(self.path(prefix), ignore_errors=True)

    def put_original(self, data: bytes) -> tuple[str, str]:
        """Content-addressed, write-once. Originals are never modified."""
        sha = hashlib.sha256(data).hexdigest()
        key = f"originals/{sha[:2]}/{sha}"
        if not self.exists(key):
            self.put(key, data)
        return key, sha

    def put_original_chunks(self, chunks, sha: str) -> str:
        """put_original for content given in pieces whose hash is already known (InFile): written a piece at a
        time, never whole in memory; checked against `sha` (a file that changed since it was hashed is refused)."""
        key = f"originals/{sha[:2]}/{sha}"
        if self.exists(key):
            for _ in chunks:  # nothing to write; the generator is finished so its file is closed
                pass
            return key
        p = self.path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
        h = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as f:
                for c in chunks:
                    h.update(c)
                    f.write(c)
            if h.hexdigest() != sha:
                raise ValueError("content changed while it was stored")
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        return key

    def disk_free_bytes(self) -> int:
        return shutil.disk_usage(self.root).free


_storage: LocalStorage | None = None


def storage() -> LocalStorage:
    global _storage
    if _storage is None:
        _storage = LocalStorage(settings().data_dir)
    return _storage
