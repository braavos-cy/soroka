"""Job queue (RQ). Priority: high = live ingest, default = user-edit re-render, low = bulk backlog.

Jobs are queued after the database change they belong to is committed. Queuing that fails (Redis down or
restarting) is logged, not raised: the change stands, and the scheduler queues work that has no job again
(pipeline.control.requeue_lost_jobs). Raising answered the request with an error although the upload or edit had
been saved, and nothing ever ran it."""
import logging

from redis import Redis
from redis.exceptions import RedisError
from rq import Queue

from .config import settings

_redis: Redis | None = None


def redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(settings().redis_url)
    return _redis


def queue(name: str) -> Queue:
    return Queue(name, connection=redis(), default_timeout=3600)


log = logging.getLogger("soroka.jobs")


def _enqueue(priority: str, func: str, *args, **kw) -> bool:
    try:
        queue(priority).enqueue(func, *args, **kw)
        return True
    except RedisError:
        log.warning("could not queue %s%s: the scheduler queues it again", func.rsplit(".", 1)[-1], args, exc_info=True)
        return False


def enqueue_document(document_id: int, priority: str = "high") -> None:
    _enqueue(priority, "soroka.pipeline.runner.process_document", document_id, job_id=f"doc-{document_id}-{_nonce()}")


_FASTER = {"low": 0, "default": 1, "high": 2}
WAITING_TTL = 24 * 3600  # a mark left by a job that was lost (Redis restarted between the two) expires


def _waiting_key(page_id: int) -> str:
    return f"page-job-waiting:{page_id}"


def enqueue_page(page_id: int, from_stage: str = "quality", priority: str = "default", force: bool = False) -> None:
    """A page job, unless one for the page is still waiting that starts at this stage or before, in this queue or a
    faster one: that job has not read the page yet, so it renders whatever was committed before this call. Two
    clicks on Reprocess (or a retry from a stale tab) rendered every page twice, with several workers at the same
    time. The waiting job is marked in Redis (stage and queue) before it is queued, and the mark is removed when
    it starts (page_job_started) or is cancelled (pipeline.control._cancel_jobs). force: queued whatever the mark
    says (the scheduler, which found no job for the page)."""
    from .pipeline.recipe import stage_index

    mine = (stage_index(from_stage), _FASTER.get(priority, 1))
    key = _waiting_key(page_id)
    try:
        if not force:
            cur = redis().get(key)
            if cur:
                stage, speed = (int(x) for x in cur.split(b":"))
                if stage <= mine[0] and speed >= mine[1]:
                    return
        redis().set(key, f"{mine[0]}:{mine[1]}", ex=WAITING_TTL)
    except RedisError:
        pass  # queued as before; _enqueue logs it if Redis is gone
    if not _enqueue(priority, "soroka.pipeline.runner.process_page_job", page_id, from_stage):
        page_job_started(page_id)  # no job after all: the mark must not hold back the next request


def page_job_started(page_id: int) -> None:
    """A page job is starting: from here on it reads the page, so a change committed later needs a job of its own."""
    try:
        redis().delete(_waiting_key(page_id))
    except RedisError:
        pass


def forget_waiting_page_jobs(page_ids) -> None:
    """Their waiting jobs were taken out of the queues: the next request for these pages queues a job again."""
    ids = list(page_ids)
    try:
        for i in range(0, len(ids), 1000):
            redis().delete(*[_waiting_key(p) for p in ids[i:i + 1000]])
    except RedisError:
        log.warning("could not clear the waiting marks of %d pages", len(ids), exc_info=True)


def enqueue_finalize(document_id: int, priority: str = "default") -> None:
    _enqueue(priority, "soroka.pipeline.control.finalize_document", document_id)


def enqueue_reindex(doc_ids: list[int]) -> None:
    """Search index of these documents made again in the background (their tags changed). Not left to the scheduler
    when Redis cannot take it: done here and now instead."""
    if not doc_ids:
        return
    try:
        queue("default").enqueue("soroka.search.reindex_job", list(doc_ids))
    except RedisError:
        log.warning("could not queue the reindex of %d documents: done in the request", len(doc_ids), exc_info=True)
        from .search import reindex_job
        reindex_job(list(doc_ids))


def queue_lengths() -> dict[str, int]:
    return {n: len(queue(n)) for n in ("high", "default", "low")}


def _nonce() -> str:
    import secrets
    return secrets.token_hex(4)
