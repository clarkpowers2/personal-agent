from concurrent.futures import ThreadPoolExecutor

from src.tasks import TaskStore


def test_claims_oldest_queued_first(tmp_path):
    store = TaskStore(tmp_path)
    store.create("started by run")  # status running: must be skipped
    first = store.create("first", status="queued")
    second = store.create("second", status="queued")
    task = store.claim_next_task()
    assert task["id"] == first and task["prompt"] == "first" and task["status"] == "running"
    assert store.get(first)["status"] == "running"
    assert store.get(second)["status"] == "queued"


def test_empty_queue_returns_none(tmp_path):
    store = TaskStore(tmp_path)
    assert store.claim_next_task() is None
    store.finish(store.create("old"), "done", "x")
    assert store.claim_next_task() is None


def test_never_returns_same_task_twice(tmp_path):
    store = TaskStore(tmp_path)
    ids = [store.create(f"t{i}", status="queued") for i in range(20)]
    with ThreadPoolExecutor(max_workers=8) as pool:  # concurrent claimers
        claimed = list(pool.map(lambda _: TaskStore(tmp_path).claim_next_task(), range(40)))
    got = [t["id"] for t in claimed if t is not None]
    assert sorted(got) == ids
    assert store.claim_next_task() is None
