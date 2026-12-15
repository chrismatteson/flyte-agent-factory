import asyncio
from types import SimpleNamespace

import pytest

from flyte_agent_factory._lane_report import read_outputs


def _file(name, body, path=None):
    async def download(target):
        with open(target, "w") as handle:
            handle.write(body)

    return SimpleNamespace(path=path or f"gs://bucket/runs/lane-x/a0/1/{name}", download=download)


TAIL = "===== 3 passed in 1.00s =====\n"
JUNIT = "<testsuites/>"


@pytest.mark.parametrize(
    "values",
    [
        {"code": "0", "tail": _file("tail", TAIL), "junit": _file("junit", JUNIT)},
        # Declared order: code, tail, junit.
        {"o0": "0", "o1": _file("tail", TAIL), "o2": _file("junit", JUNIT)},
        # OSS Flyte: positional names in sorted order, so o1 is the junit report.
        {"o0": "0", "o1": _file("junit", JUNIT), "o2": _file("tail", TAIL)},
    ],
    ids=["named", "declared-order", "sorted-order"],
)
def test_reports_are_read_by_what_they_are_not_where_they_landed(values):
    assert asyncio.run(read_outputs(values)) == (0, TAIL, JUNIT)


def test_unrecognisable_positional_reports_keep_the_declared_order():
    values = {"o0": "1", "o1": _file("", TAIL, "gs://b/x"), "o2": _file("", JUNIT, "gs://b/y")}
    assert asyncio.run(read_outputs(values)) == (1, TAIL, JUNIT)
