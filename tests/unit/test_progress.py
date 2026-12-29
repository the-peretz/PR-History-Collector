import json
from unittest.mock import Mock

from collector.progress import publish, read_progress

JOB = "history-" + "a" * 32


def test_progress_is_optional_and_bound_to_the_run(monkeypatch):
    store = Mock()
    monkeypatch.delenv("TRIGGER", raising=False)
    monkeypatch.setenv("JOB_NAME", JOB)
    publish(store, "demo/shop", 5, 4, 40)
    store.write.assert_not_called()
    monkeypatch.setenv("TRIGGER", "portal")
    publish(store, "demo/shop", 5, 4, 40)
    key, body, _ = store.write.call_args.args
    assert key == f"_runs/progress/{JOB}.json"
    store.read.return_value = body
    run = dict(repo="demo/shop", job_name=JOB, started=100)
    assert read_progress(store, run, 110) == dict(scanned=5, saved=4, total=40, elapsed=10, eta=70)
    assert read_progress(store, dict(run, repo="demo/other"), 110) is None
    assert read_progress(store, dict(run, job_name="history-" + "b"*32), 110) is None
    for values in (dict(total=None), dict(scanned=0, saved=0)):
        store.read.return_value = json.dumps(dict(json.loads(body), **values)).encode()
        assert read_progress(store, run, 110)["eta"] is None
    store.read.return_value = b"{}"
    assert read_progress(store, run, 110) is None
    store.write.side_effect = OSError
    publish(store, "demo/shop", 0, 0, None)
