import pytest

from flyte_agent_factory import _slow_lane


@pytest.fixture
def cannot_attach(monkeypatch):
    monkeypatch.setenv(_slow_lane.ENV_VAR, "child")

    def fail_attach():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(_slow_lane, "_attach", fail_attach)


def test_remote_lane_attach_failure_never_runs_locally(monkeypatch, capsys):
    """A remote lane in a run is launched with `--no-local`: an attach failure runs nothing here."""
    monkeypatch.setenv(_slow_lane.ENV_VAR, "child")

    def fail_attach():
        raise RuntimeError("unavailable")

    def run_local(*args: object) -> int:
        raise AssertionError("ran locally")

    monkeypatch.setattr(_slow_lane, "_attach", fail_attach)
    monkeypatch.setattr(_slow_lane, "_run_local", run_local)
    assert _slow_lane.main(["--no-local"]) == _slow_lane.NOT_RUN
    assert "not run" in capsys.readouterr().err


def test_attach_failure_runs_locally_because_no_child_was_launched(cannot_attach, monkeypatch, capsys):
    ran: list[tuple[object, ...]] = []

    def run_local(*args: object) -> int:
        ran.append(args)
        return 0

    monkeypatch.setattr(_slow_lane, "_run_local", run_local)
    assert _slow_lane.main([]) == 0
    assert ran and "running locally" in capsys.readouterr().err


def test_attach_failure_with_no_local_runs_nothing_here(cannot_attach, monkeypatch, capsys):
    monkeypatch.setattr(_slow_lane, "_run_local", lambda *args: pytest.fail("ran locally"))
    assert _slow_lane.main(["--no-local"]) == _slow_lane.NOT_RUN
    assert "not run here" in capsys.readouterr().err
