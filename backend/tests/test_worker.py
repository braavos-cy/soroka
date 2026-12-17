import subprocess
import sys


def test_the_worker_loads_the_pipeline_before_forking_jobs():
    """RQ forks a process per job from the worker: the pipeline must be imported in the worker itself (see
    soroka/worker.py), without connecting to anything a forked job would then share."""
    code = ("import sys, soroka.worker as w, rq.worker; "
            "assert issubclass(w.Worker, rq.worker.Worker); "
            "assert 'soroka.pipeline.runner' in sys.modules and 'cv2' in sys.modules; "
            "from soroka.db import engine; assert engine.pool.checkedin() == 0 and engine.pool.checkedout() == 0")
    subprocess.run([sys.executable, "-c", code], check=True)
