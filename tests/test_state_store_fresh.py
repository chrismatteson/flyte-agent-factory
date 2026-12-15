"""Fresh reads share a fetch: one that began after a caller arrived is fresh enough for that caller."""

from __future__ import annotations

import subprocess
import threading
import time

import pytest

from flyte_agent_factory import _state_store as ss
from tests.state_git import make_remote, make_store

THREADS = 16


def count_fetches(store, *, delay=0.0, hold: threading.Event | None = None):
    """Wrap `store._fetch`: sleep `delay` before it begins, and wait for `hold` after it ends."""
    calls = []
    real = store._fetch

    def fetch():
        calls.append(time.time())
        time.sleep(delay)
        real()
        if hold is not None:
            hold.wait(10)

    store._fetch = fetch
    return calls


def test_concurrent_fresh_reads_share_fetches_and_see_earlier_writes(tmp_path):
    remote = make_remote(tmp_path)
    store = make_store(tmp_path, remote=remote)
    writer = make_store(tmp_path, remote=remote, name="writer")
    writer.write({"k": b"before"}, "write")
    # The delay stands in for the ~1 s a real fetch takes: every thread arrives while the first waits.
    fetches = count_fetches(store, delay=0.5)
    barrier = threading.Barrier(THREADS)
    seen = []

    def reader():
        barrier.wait()
        seen.append(store.read("k", fresh=True))

    threads = [threading.Thread(target=reader) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert seen == [b"before"] * THREADS
    # Without sharing this is THREADS (16): each caller took the lock in turn and fetched.
    assert len(fetches) <= 2, len(fetches)


def test_a_read_that_arrives_after_a_fetch_began_fetches_again(tmp_path):
    remote = make_remote(tmp_path)
    store = make_store(tmp_path, remote=remote)
    writer = make_store(tmp_path, remote=remote, name="writer")
    release = threading.Event()
    fetches = count_fetches(store, hold=release)
    first = threading.Thread(target=lambda: store.read("k", fresh=True))
    first.start()
    while not fetches:
        time.sleep(0.01)
    # The first fetch has begun and holds the lock; this write is after it, and the second caller is too.
    writer.write({"k": b"after"}, "write")
    result = []
    second = threading.Thread(target=lambda: result.append(store.read("k", fresh=True)))
    second.start()
    time.sleep(0.2)
    release.set()
    first.join()
    second.join()
    assert len(fetches) == 2
    assert result == [b"after"]


def test_a_failed_fetch_does_not_count_as_fresh(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    fetches = count_fetches(store)
    real_run = store._run
    failing = True

    def run(*args, **kwargs):
        if failing and args[0] == "fetch":
            return subprocess.CompletedProcess(args, 1, b"", b"fatal: unable to access")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(store, "_run", run)
    with pytest.raises(ss.StateError):
        store.read("k", fresh=True)
    assert store._fetch_number(ss._FETCH_DONE) == 0
    failing = False
    assert store.read("k", fresh=True) is None
    assert len(fetches) == 2  # the failure did not satisfy the second caller
    assert store._fetch_number(ss._FETCH_DONE) == 2


def test_processes_of_a_pod_share_the_fetch_number_through_the_cache(tmp_path):
    remote = make_remote(tmp_path)
    one = make_store(tmp_path, remote=remote)
    other = ss.StateStore(str(remote), one.branch, one.cache_dir, ttl=0.0)
    one.read("k", fresh=True)
    assert other._fetch_number(ss._FETCH_DONE) == one._fetch_number(ss._FETCH_STARTED) == 1


def test_a_fetch_before_another_process_wiped_the_cache_does_not_satisfy_a_waiting_read(tmp_path):
    """A wipe (another process clearing a corrupt cache) leaves nothing a fresh read takes for fetched."""
    remote = make_remote(tmp_path)
    store = make_store(tmp_path, remote=remote)
    other = ss.StateStore(str(remote), store.branch, store.cache_dir, ttl=0.0)
    writer = make_store(tmp_path, remote=remote, name="writer")
    writer.write({"k": b"v1"}, "write")
    store.read("k", fresh=True)
    with other._locked():
        other._wipe()
    assert store.read("k", fresh=True) == b"v1"


def test_a_clock_stepping_back_cannot_make_a_read_skip_its_fetch(tmp_path, monkeypatch):
    remote = make_remote(tmp_path)
    store = make_store(tmp_path, remote=remote)
    writer = make_store(tmp_path, remote=remote, name="writer")
    writer.write({"k": b"v1"}, "write")
    assert store.read("k", fresh=True) == b"v1"
    writer.write({"k": b"v2"}, "write")
    monkeypatch.setattr(time, "time", lambda: 0.0)  # the wall clock jumps back past the last fetch
    assert store.read("k", fresh=True) == b"v2"


def test_an_unreadable_fetch_number_makes_a_fresh_read_fetch(tmp_path):
    store = make_store(tmp_path)
    fetches = count_fetches(store)
    store.read("k", fresh=True)
    (store.cache_dir / ss._FETCH_DONE).write_text("garbage")
    store.read("k", fresh=True)
    assert len(fetches) == 2
