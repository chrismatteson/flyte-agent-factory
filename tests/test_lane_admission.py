from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from flyte_agent_factory import _lane_admission as admission
from flyte_agent_factory import _lane_recovery as recovery
from tests.state_git import make_remote, make_store

HEAD = "a" * 40


def remote(n):
    return recovery.RemoteExecution(f"run-{n}", "project", "domain", "tree", "history", (), "pytest", "image")


def test_cap_restart_and_terminal_evidence(tmp_path):
    repo = make_remote(tmp_path)
    store = make_store(tmp_path, remote=repo, name="one")
    gate = admission.Admission(store, "request", 1)
    assert gate.acquire("run", HEAD, "fast", 0, 1, "owner", remote(0))
    restarted = admission.Admission(make_store(tmp_path, remote=repo, name="two"), "request", 1, recover=True)
    assert not restarted.acquire("run", HEAD, "slow", 0, 1, "other", remote(1))
    with pytest.raises(ValueError):
        restarted.release(
            "run", HEAD, "fast", 0, 1, "owner", terminal=recovery.TerminalEvidence(remote(1), "failed")
        )
    restarted.release(
        "run", HEAD, "fast", 0, 1, "owner", terminal=recovery.TerminalEvidence(remote(0), "failed")
    )
    restarted.release(
        "run", HEAD, "fast", 0, 1, "owner", terminal=recovery.TerminalEvidence(remote(0), "failed")
    )
    assert restarted.acquire("run", HEAD, "slow", 0, 1, "other", remote(1))
    with pytest.raises(ValueError):
        gate.acquire("run", HEAD, "fast", 0, 1, "owner", remote(0))


def test_concurrent_cap_and_binding(tmp_path):
    repo = make_remote(tmp_path)
    gates = [admission.Admission(make_store(tmp_path, remote=repo, name=str(i)), "gate", 1) for i in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda i: gates[i].acquire("run", HEAD, "fast", i, 1, str(i), remote(i)), range(2))
        )
    assert sorted(results) == [False, True]
    winner = results.index(True)
    assert gates[winner].acquire("run", HEAD, "fast", winner, 1, str(winner), remote(winner))
    with pytest.raises(ValueError):
        gates[winner].acquire("run", HEAD, "fast", winner, 1, "different", remote(winner))
    with pytest.raises(ValueError):
        gates[winner].acquire(
            "run", HEAD, "fast", winner, 1, str(winner), replace(remote(winner), image="other")
        )


def test_corrupt_and_missing_fail_closed(tmp_path):
    store = make_store(tmp_path)
    gate = admission.Admission(store, "gate", 1)
    store.write({gate.key: b"{}"}, "corrupt")
    with pytest.raises(admission.AdmissionError):
        gate.acquire("run", HEAD, "fast", 0, 1, "owner", remote(0))
    with pytest.raises(admission.AdmissionError):
        admission.Admission(store, "missing", 1, recover=True)


def test_processes_and_restart(tmp_path):
    import subprocess
    import sys

    repo = make_remote(tmp_path)
    store = make_store(tmp_path, remote=repo, name="parent")
    admission.Admission(store, "gate", 1)
    script = """
from pathlib import Path
import sys
from flyte_agent_factory import _lane_admission as a, _lane_recovery as r, _state_store as s
store = s.StateStore(sys.argv[1], sys.argv[2], Path(sys.argv[3]), ttl=0, retries=30)
gate = a.Admission(store, "gate", 1, recover=True)
i = int(sys.argv[4])
remote = r.RemoteExecution(f"run-{i}", "project", "domain", "tree", "history", (), "pytest", "image")
print(int(gate.acquire("run", "a" * 40, "fast" if i == 0 else "slow", 0, 1, str(i), remote)))
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(repo), store.branch, str(tmp_path / f"child-{i}"), str(i)],
            stdout=subprocess.PIPE,
            text=True,
        )
        for i in range(2)
    ]
    results = [p.communicate(timeout=60) for p in processes]
    assert all(p.returncode == 0 for p in processes)
    assert sorted(out.strip() for out, _ in results) == ["0", "1"]
    restarted = admission.Admission(
        make_store(tmp_path, remote=repo, name="restart"), "gate", 1, recover=True
    )
    assert not restarted.acquire("run", HEAD, "other", 0, 1, "third", remote(3))


def test_unlimited_and_cap_mismatch(tmp_path):
    store = make_store(tmp_path)
    gate = admission.Admission(store, "unlimited", None)
    for i in range(3):
        assert gate.acquire("run", HEAD, "fast", i, 1, str(i), remote(i))
    with pytest.raises(admission.AdmissionError):
        admission.Admission(store, "unlimited", 1)


def test_a_closing_release_refuses_every_later_acquire_of_either_lane(tmp_path):
    repo = make_remote(tmp_path)
    gate = admission.Admission(make_store(tmp_path, remote=repo, name="one"), "request", 2)
    assert gate.acquire("run", HEAD, "fast", 0, 2, "owner", remote(0))
    assert gate.read_closed() is None
    terminal = recovery.TerminalEvidence(remote(0), "aborted")
    gate.release("run", HEAD, "fast", 0, 2, "owner", terminal=terminal, close=True)
    assert gate.read_closed() == admission.Closed("fast", 0)
    other = admission.Admission(make_store(tmp_path, remote=repo, name="two"), "request", 2, recover=True)
    with pytest.raises(admission.RequestClosed) as refused:
        other.acquire("run", HEAD, "slow", 1, 1, "other", remote(1))
    assert refused.value.closed == admission.Closed("fast", 0)
    # The permit was released in the same transaction, and a repeated release leaves the marker as it is.
    assert other.list_owned("run", HEAD, "fast", "owner") == []
    gate.release("run", HEAD, "fast", 0, 2, "owner", terminal=terminal)
    assert other.read_closed() == admission.Closed("fast", 0)


def test_a_handoff_keeps_the_slot_for_the_same_shards_retry(tmp_path):
    gate = admission.Admission(make_store(tmp_path), "request", 1)
    assert gate.acquire("run", HEAD, "fast", 0, 1, "owner", remote(0))
    unplaced = recovery.TerminalEvidence(remote(0), "aborted")
    # The slot stays held until the retry takes it over: a waiting shard cannot take it in between.
    assert not gate.acquire("run", HEAD, "fast", 1, 1, "owner", remote(1))
    assert gate.acquire("run", HEAD, "fast", 0, 2, "owner", remote(2), handoff=(1, unplaced))
    assert not gate.acquire("run", HEAD, "fast", 1, 1, "owner", remote(1))
    # The handoff released the first attempt's permit: its own release is now a no-op.
    gate.release("run", HEAD, "fast", 0, 1, "owner", terminal=unplaced)
    assert [number for _, number, _ in gate.list_owned("run", HEAD, "fast", "owner")] == [2]


def test_a_record_without_a_marker_still_reads_and_a_bad_marker_fails_closed(tmp_path):
    import json

    store = make_store(tmp_path)
    gate = admission.Admission(store, "request", 1)
    raw = store.read(gate.key, fresh=True)
    assert raw is not None
    body = json.loads(raw)
    assert "closed" not in body
    assert gate.read_closed() is None
    for marker in ({"lane": "", "shard": 0}, {"lane": "fast", "shard": -1}, {"lane": "fast"}, "fast"):
        written = json.dumps({**body, "closed": marker}).encode()
        store.write({gate.key: written}, "corrupt the marker")
        with pytest.raises(admission.AdmissionError):
            gate.read_closed()
