import time

from soroka import scheduler


def test_a_failing_task_does_not_stop_the_others(monkeypatch):
    ran = []

    def boom():
        ran.append("boom")
        raise RuntimeError("x")

    def ok():
        ran.append("ok")

    monkeypatch.setattr(scheduler, "TASKS", [(boom, 0), (ok, 0)])

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", stop)
    try:
        scheduler.main()
    except KeyboardInterrupt:
        pass
    assert ran == ["boom", "ok"]
