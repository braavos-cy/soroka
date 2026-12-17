"""The page workers' RQ worker (docker-compose.yml: rq worker --worker-class soroka.worker.Worker).

RQ runs every job in a new process forked from the worker. The worker itself never imported the pipeline, so every
job imported it again: OpenCV, onnxruntime, the PDF libraries and the rest, about 1.1 s of every page job, which is
eight times what a born-digital PDF page takes to process (0.14 s). Imported here once, in the worker, before any
fork: every job finds it loaded.

Only modules are loaded. Nothing connects to the database or Redis at import (the engine connects on first use, in
the job), so no connection is shared between the jobs' processes. The models are not loaded here: kept by each of the
4 workers they took ~390 MB more memory each, all the time, to save ~0.3 s a page."""
from rq.worker import Worker as _RQWorker

import soroka.pipeline.runner  # noqa: F401  (what process_document / process_page_job need)


class Worker(_RQWorker):
    pass
