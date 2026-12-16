"""Integration tests: real API, real pipeline jobs, a throwaway database. Started by run.sh, which sets
SOROKA_TEST_DATABASE_URL / SOROKA_TEST_REDIS_URL. The database is dropped and recreated and Redis flushed, so only a
database named soroka_test is accepted."""
import io
import json
import os
import random
import subprocess

import pytest

DB_URL = os.environ["SOROKA_TEST_DATABASE_URL"]
REDIS_URL = os.environ["SOROKA_TEST_REDIS_URL"]
if not DB_URL.rstrip("/").endswith("/soroka_test"):
    raise RuntimeError("integration tests wipe their database: SOROKA_TEST_DATABASE_URL must name soroka_test")
# before anything reads the settings (cached)
os.environ.update({"DATABASE_URL": DB_URL, "REDIS_URL": REDIS_URL, "COOKIE_SECURE": "false",
                   "SOROKA_DEV_NO_PASSWORD": "true", "BOOTSTRAP_ADMIN_PASSWORD": "Integration-test-pass-1",
                   "CLAMAV_HOST": "", "TESSERACT_THREADS": "2"})

from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from sqlalchemy import text  # noqa: E402

from soroka.config import settings  # noqa: E402

assert settings().database_url == DB_URL, "settings were read before the test database was set"

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TABLES = ("document, page, recipe, file_original, ingest_event, folder, tag, rejected_item, document_version, "
          "stage_candidate, correction_log, setting, audit_log, registered_chat, search_word")


def alembic(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["alembic", *args], cwd=BACKEND, capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": BACKEND})


def reset_schema() -> None:
    from soroka.db import engine
    with engine.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))


@pytest.fixture(scope="session", autouse=True)
def database():
    """A brand-new database, set up the way a new install does it (the API container's start: alembic upgrade)."""
    reset_schema()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr[-3000:]
    from soroka import bootstrap
    bootstrap.main()
    yield


@pytest.fixture(autouse=True)
def clean(database):
    from soroka.db import engine
    from soroka.jobs import redis
    with engine.begin() as c:
        c.execute(text(f"TRUNCATE {TABLES} CASCADE"))
    redis().flushdb()
    yield


@pytest.fixture
def api():
    from fastapi.testclient import TestClient

    from soroka.main import app
    return Api(TestClient(app, headers={"X-Requested-With": "soroka"}))


class Api:
    def __init__(self, client):
        self.c = client

    def __getattr__(self, name):
        return getattr(self.c, name)

    def upload(self, files: list[tuple[str, bytes]], **meta) -> list[int]:
        r = self.c.post("/api/ingest", files=[("files", (n, b, "image/jpeg")) for n, b in files],
                        data={"meta": json.dumps(meta)})
        assert r.status_code == 200, r.text
        return r.json()["document_ids"]

    def doc(self, i: int) -> dict:
        r = self.c.get(f"/api/documents/{i}")
        assert r.status_code == 200, r.text
        return r.json()

    def page(self, i: int) -> dict:
        return self.c.get(f"/api/pages/{i}").json()

    def settings(self, **kw) -> None:
        r = self.c.put("/api/admin/settings", json=kw)
        assert r.status_code == 200, r.text

    def strict(self) -> None:
        """Acceptance thresholds no photo passes: the classifier calls everything "not a document"."""
        self.settings(accept_doc_threshold=1.0, accept_reject_threshold=1.0)

    def listed(self, view: str) -> set[int]:
        return {d["id"] for d in self.c.get(f"/api/documents?view={view}").json()["items"]}


def run_jobs(max_jobs: int | None = None) -> None:
    """Runs the queued pipeline jobs here, in this process, until the queues are empty (or max_jobs ran)."""
    from rq import SimpleWorker

    from soroka.jobs import queue, redis
    SimpleWorker([queue("high"), queue("default"), queue("low")], connection=redis()).work(
        burst=True, max_jobs=max_jobs, logging_level="WARNING")


_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
PHOTO_SIZE = (2000, 2600)


RUSSIAN_WORDS = "договор аренды помещения сторона обязуется оплатить сумму рублей срок месяц акт подпись".split()


def document_photo(seed: int, words: list[str] = RUSSIAN_WORDS) -> bytes:
    """A white page of text (Russian unless other words are given) photographed on a dark desk (it needs cropping)."""
    rnd = random.Random(seed)
    font = ImageFont.truetype(_FONT, 34)
    page = Image.new("RGB", (1240, 1754), "white")
    d = ImageDraw.Draw(page)
    for y in range(120, 1600, 60):
        d.text((100, y), " ".join(rnd.choice(words) for _ in range(6)), fill="black", font=font)
    bg = Image.new("RGB", PHOTO_SIZE, (45, 40, 38))
    bg.paste(page, (380, 420))
    buf = io.BytesIO()
    bg.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def noise_photo(seed: int) -> bytes:
    rnd = random.Random(seed)
    img = Image.new("RGB", (1200, 900))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(1200 * 900)])
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()
