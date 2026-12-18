"""Page jobs: a waiting job covers later requests for its page (jobs.enqueue_page)."""


class _Redis:
    def __init__(self):
        self.d = {}

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v, ex=None):
        self.d[k] = v.encode()

    def delete(self, *ks):
        for k in ks:
            self.d.pop(k, None)


def test_a_page_job_is_not_queued_again_while_one_that_covers_it_waits(monkeypatch):
    from soroka import jobs
    r, queued = _Redis(), []
    monkeypatch.setattr(jobs, "redis", lambda: r)
    monkeypatch.setattr(jobs, "_enqueue", lambda prio, fn, *a, **kw: queued.append((prio, *a)) or True)
    jobs.enqueue_page(1, "quality", "default")
    jobs.enqueue_page(1, "quality", "default")  # a second Reprocess click
    jobs.enqueue_page(1, "ocr", "low")  # later stage, slower queue: covered
    assert queued == [("default", 1, "quality")]
    jobs.enqueue_page(1, "crop", "high")  # faster queue: queued
    jobs.enqueue_page(2, "ocr", "default")
    jobs.enqueue_page(2, "crop", "default")  # earlier stage: queued
    assert queued[1:] == [("high", 1, "crop"), ("default", 2, "ocr"), ("default", 2, "crop")]
    jobs.page_job_started(1)  # it reads the page from now on: a later change needs a job of its own
    jobs.enqueue_page(1, "ocr", "default")
    jobs.forget_waiting_page_jobs([2])  # its job was taken out of the queue (the document was stopped)
    jobs.enqueue_page(2, "ocr", "default")
    jobs.enqueue_page(2, "ocr", "default", force=True)  # the scheduler found no job for it
    assert queued[4:] == [("default", 1, "ocr"), ("default", 2, "ocr"), ("default", 2, "ocr")]
