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


def _enqueue(priority: str, func: str, *args, **kw) -> None:
    try:
        queue(priority).enqueue(func, *args, **kw)
    except RedisError:
        log.warning("could not queue %s%s: the scheduler queues it again", func.rsplit(".", 1)[-1], args, exc_info=True)


def enqueue_document(document_id: int, priority: str = "high") -> None:
    _enqueue(priority, "soroka.pipeline.runner.process_document", document_id, job_id=f"doc-{document_id}-{_nonce()}")


def enqueue_page(page_id: int, from_stage: str = "quality", priority: str = "default") -> None:
    _enqueue(priority, "soroka.pipeline.runner.process_page_job", page_id, from_stage)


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
