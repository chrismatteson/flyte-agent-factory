"""Measure N concurrent fresh state-store reads from this pod, as FINDINGS item 6 did (read-only).

    PYTHONPATH=src python3 evidence/measure_fresh_reads.py [N ...]

Each of N threads calls `store.read(key, fresh=True)` on one shared store (the pod's configured state store,
`_state_store.current()`) and the median and maximum latency are printed, with the number of git fetches the
store ran when it counts them. Nothing is written to the store.
"""

from __future__ import annotations

import statistics
import sys
import threading
import time

from flyte_agent_factory import _state_store


def measure(store: _state_store.Store, n: int, key: str) -> tuple[float, float, int]:
    """Return (median s, max s, fetches) for `n` concurrent fresh reads of `key`."""
    fetches = getattr(store, "fetches", None)
    times: list[float] = []
    lock = threading.Lock()
    barrier = threading.Barrier(n)

    def one() -> None:
        barrier.wait()
        start = time.monotonic()
        store.read(key, fresh=True)
        with lock:
            times.append(time.monotonic() - start)

    threads = [threading.Thread(target=one) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    after = getattr(store, "fetches", None)
    count = after - fetches if isinstance(after, int) and isinstance(fetches, int) else -1
    return statistics.median(times), max(times), count


def main() -> int:
    """Print the latency table for each requested concurrency (default 1 and 16)."""
    sizes = [int(a) for a in sys.argv[1:]] or [1, 16]
    store = _state_store.current()
    store.read("lane-measure/none", fresh=True)  # warm the cache once
    print("| concurrent fresh reads | median | max | fetches |")
    print("|---|---|---|---|")
    for n in sizes:
        med, top, count = measure(store, n, "lane-measure/none")
        print(f"| {n} | {med:.2f} s | {top:.2f} s | {count if count >= 0 else 'n/a'} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
