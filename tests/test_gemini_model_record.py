"""Gemini model and thinking selection: what reaches `agy`, and what each turn records about the run."""

import json
import os
from pathlib import Path

import pytest

from flyte_agent_factory import _gemini_turns, _policy, _profile, _usage
from flyte_agent_factory._gemini import GeminiProcess
from tests.test_profile import EXAMPLE


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")


@pytest.fixture
def fake_agy(tmp_path: Path) -> Path:
    """An `agy` that records its argv and, like the real one, echoes `--model` in `init` when it is given."""
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['ARGV_FILE']).write_text(json.dumps(sys.argv[1:]))\n"
        "init = {'cwd': '/w', 'tools': [], 'permission_mode': 'request-review'}\n"
        "if '--model' in sys.argv and not os.environ.get('NO_MODEL'):\n"
        "    init['model'] = os.environ.get('REPORT_MODEL') or sys.argv[sys.argv.index('--model') + 1]\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'c-1', 'init': init}), flush=True)\n"
        "usage = {'input_tokens': 11, 'output_tokens': 7, 'thinking_tokens': 5,\n"
        "         'cache_read_tokens': 3, 'total_tokens': 26}\n"
        "result = {'conversation_id': 'c-1', 'status': 'SUCCESS', 'response': 'OK',\n"
        "          'duration_seconds': 2.5,\n"
        "          'num_turns': 2, 'usage': usage}\n"
        "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
    )
    cli.chmod(0o755)
    return cli


async def run_turn(tmp_path, fake_agy, *, model="", effort="", **env):
    rows: list[str] = []
    argv_file = tmp_path / "argv.json"
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(argv_file), **env},
        command=str(fake_agy),
        model=model,
        effort=effort,
        on_turn=rows.append,
    )
    assert await process.submit("Reply OK")
    assert await process.wait() == 0
    return process, rows, json.loads(argv_file.read_text())


@pytest.mark.asyncio
async def test_model_and_thinking_reach_agy_and_the_reported_model_is_recorded(tmp_path, fake_agy):
    process, rows, argv = await run_turn(tmp_path, fake_agy, model="neon", effort="high")
    assert argv[argv.index("--model") + 1] == "neon"
    assert argv[argv.index("--effort") + 1] == "high"
    assert process.turn_records == [
        {
            "requested_model": "neon",
            "reported_model": "neon",
            "thinking": "high",
            "status": "SUCCESS",
            "agy_response": "",
            "duration_seconds": 2.5,
            "num_turns": 2,
            "usage": {
                "input_tokens": 11,
                "output_tokens": 7,
                "thinking_tokens": 5,
                "cache_read_tokens": 3,
                "total_tokens": 26,
            },
        }
    ]
    assert rows == ["gemini turn: neon; thinking high; 2.5s, 2 turns; tokens in 11 out 7 thinking 5 cached 3"]
    ledger = (tmp_path / "state" / "gemini-turns.jsonl").read_text().splitlines()
    assert json.loads(ledger[0]) == process.turn_records[0]


@pytest.mark.asyncio
async def test_unset_model_is_recorded_as_not_reported(tmp_path, fake_agy):
    process, rows, argv = await run_turn(tmp_path, fake_agy)
    assert "--model" not in argv and "--effort" not in argv
    assert process.turn_records[0]["reported_model"] == ""
    assert rows[0].startswith(
        "gemini turn: model not reported by agy (requested: agy default); thinking agy default;"
    )


@pytest.mark.asyncio
async def test_requested_model_is_not_echoed_when_agy_reports_none(tmp_path, fake_agy):
    _, rows, _ = await run_turn(tmp_path, fake_agy, model="carbon", NO_MODEL="1")
    assert rows[0].startswith("gemini turn: model not reported by agy (requested: carbon);")


@pytest.mark.asyncio
async def test_a_reported_model_that_differs_from_the_request_is_shown(tmp_path, fake_agy):
    process, rows, _ = await run_turn(tmp_path, fake_agy, model="neon", REPORT_MODEL="hydrogen")
    assert process.turn_records[0]["reported_model"] == "hydrogen"
    assert rows[0].startswith("gemini turn: MODEL MISMATCH: requested neon, agy reported hydrogen;")


@pytest.mark.asyncio
async def test_worker_usage_trailer_carries_model_and_tokens(tmp_path, fake_agy):
    process, _, _ = await run_turn(tmp_path, fake_agy, model="neon", effort="low")
    clean, rec = _usage._split_usage("answer" + _gemini_turns.format_trailer(process.turn_records))
    assert clean == "answer"
    assert rec["models"] == ["neon"]
    assert (rec["input_tokens"], rec["output_tokens"], rec["cache_read_input_tokens"]) == (11, 7, 3)
    assert (rec["engine"], rec["effort"], rec["turns"]) == ("gemini", "low", 2)

    process, _, _ = await run_turn(tmp_path, fake_agy, model="neon", NO_MODEL="1")
    _, rec = _usage._split_usage(_gemini_turns.format_trailer(process.turn_records))
    assert rec["models"] == [_gemini_turns.NOT_REPORTED]


def test_a_stream_that_reports_nothing_adds_no_trailer():
    turn = _gemini_turns.build_record([], {"status": "SUCCESS"}, requested="x", thinking="")
    assert _gemini_turns.format_trailer([turn]) == ""


def test_thinking_is_read_per_role_and_validated(monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_JUDGE_GEMINI_MODEL", "neon")
    monkeypatch.setenv("AGENT_FACTORY_JUDGE_GEMINI_THINKING", " XHigh ")
    assert _policy.resolve_gemini("judge") == _policy.Setting("neon", "xhigh")
    assert _policy.resolve_gemini("delegate") == _policy.Setting("", "")
    monkeypatch.setenv("AGENT_FACTORY_JUDGE_GEMINI_THINKING", "extra-high")
    with pytest.raises(ValueError, match=r"JUDGE_GEMINI_THINKING.*low, medium, high, xhigh, max"):
        _policy.resolve_gemini("judge")


@pytest.mark.parametrize(
    "key", ["JUDGE_GEMINI_THINKING", "DELEGATE_GEMINI_THINKING", "AUTHOR_GEMINI_THINKING"]
)
def test_profile_accepts_thinking_levels_and_refuses_others(key):
    text = EXAMPLE.read_text().replace("[policy]\n", f'[policy]\n{key} = "high"\n', 1)
    assert _profile.parse(text, "example.toml").policy_env[f"AGENT_FACTORY_{key}"] == "high"
    text = EXAMPLE.read_text().replace("[policy]\n", f'[policy]\n{key} = "extra-high"\n', 1)
    with pytest.raises(_profile.ProfileError, match=rf"{key}.*low, medium, high, xhigh, max"):
        _profile.parse(text, "example.toml")


def test_a_judge_concern_falls_back_to_the_judge_keys_model_and_thinking_separately(monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_JUDGE_GEMINI_MODEL", "x")
    monkeypatch.setenv("AGENT_FACTORY_JUDGE_GEMINI_THINKING", "low")
    assert _policy.resolve_gemini("correctness") == _policy.Setting("x", "low")
    monkeypatch.setenv("AGENT_FACTORY_CRAFT_GEMINI_MODEL", "y")
    assert _policy.resolve_gemini("craft") == _policy.Setting("y", "low")
    assert _policy.resolve_gemini("completeness").model == "x"
    monkeypatch.setenv("AGENT_FACTORY_CRAFT_GEMINI_THINKING", "max")
    assert _policy.resolve_gemini("craft") == _policy.Setting("y", "max")
    # Not a judge concern: no fallback.
    assert _policy.resolve_gemini("delegate") == _policy.Setting("", "")


def test_a_bad_judge_thinking_is_refused_for_a_concern(monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_JUDGE_GEMINI_THINKING", "extra-high")
    with pytest.raises(ValueError, match=r"JUDGE_GEMINI_THINKING.*low, medium"):
        _policy.resolve_gemini("craft")


def _worker_trailer(requested="neon", reported="carbon"):
    turn = _gemini_turns.build_record(
        [{"event": "init", "init": {"model": reported}}],
        {"status": "SUCCESS", "duration_seconds": 2.5, "num_turns": 2, "usage": {"thinking_tokens": 5}},
        requested=requested,
        thinking="low",
    )
    return "answer" + _gemini_turns.format_trailer([turn])


def test_a_worker_trailer_reaches_the_ledger_and_a_mismatch_the_timeline(monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", True)
    rows: list[tuple[str, str]] = []
    timeline = type("T", (), {"row": lambda self, icon, text: rows.append((icon, text))})()
    _usage._ingest_subagent_usage(_worker_trailer(), "dev", 0, timeline, engine="gemini")
    row = _session_config._usage["dev@0"]
    assert row["requested_models"] == ["neon"]
    assert row["models"] == ["carbon"]
    assert (row["thinking_tokens"], row["turns"], row["duration_seconds"]) == (5, 2, 2.5)
    assert any("MODEL MISMATCH: requested neon, agy reported carbon" in text for _, text in rows)


def test_a_replayed_worker_call_is_neither_counted_nor_shown_twice(monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", True)
    rows: list[tuple[str, str]] = []
    timeline = type("T", (), {"row": lambda self, icon, text: rows.append((icon, text))})()
    for _ in range(2):
        _usage._ingest_subagent_usage(_worker_trailer(), "dev", 0, timeline, engine="gemini", call_id="c1")
    assert _session_config._usage["dev@0"]["calls"] == 1
    assert sum("MODEL MISMATCH" in text for _, text in rows) == 1


def test_a_claude_record_has_no_gemini_fields_in_the_ledger(monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", True)
    _usage._record_usage("dev", 0, {"input_tokens": 4, "models": ["opus"], "engine": "claude", "turns": 7})
    row = _session_config._usage["dev@0"]
    assert row["models"] == ["opus"] and row["input_tokens"] == 4
    assert not {"requested_models", "thinking_tokens", "turns", "duration_seconds"} & row.keys()


def test_the_summary_row_lists_models_when_they_agree_or_are_many():
    rec = {"requested_models": ["a", "b"], "models": ["a"], "turns": 1, "duration_seconds": 1.0}
    text = _gemini_turns.format_summary_row("dev", rec)
    assert "MODEL MISMATCH" not in text and "requested a, b; agy reported a" in text


def test_gemini_usage_is_not_claude_usage(monkeypatch):
    """A Gemini record, like a Codex one, stays out of the Claude hourly ledger."""
    from flyte_agent_factory import _usage_hours

    seen: list[float] = []

    def read_ledger(at: float) -> dict[str, object]:
        seen.append(at)
        return {}

    monkeypatch.setattr(_usage_hours, "read_ledger", read_ledger)
    _usage_hours.record_subagent({"engine": "gemini", "input_tokens": 5}, "acct", 0.0)
    assert seen == []
    _usage_hours.record_subagent({"engine": "codex", "input_tokens": 5}, "acct", 0.0)
    assert seen == []


def test_requested_models_survive_a_restart(monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", True)
    _usage._ingest_subagent_usage(_worker_trailer(), "dev", 0, None, engine="gemini")
    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", False)
    _session_config._load_usage()
    assert _session_config._usage["dev@0"]["requested_models"] == ["neon"]


def _worker_rows(requested, reported):
    turn = _gemini_turns.build_record(
        [{"event": "init", "init": {"model": reported}}] if reported else [],
        {
            "status": "SUCCESS",
            "duration_seconds": 2.5,
            "num_turns": 2,
            "usage": {"input_tokens": 11, "output_tokens": 7, "thinking_tokens": 5, "cache_read_tokens": 3},
        },
        requested=requested,
        thinking="low",
    )
    rows: list[str] = []
    timeline = type("T", (), {"row": lambda self, icon, text: rows.append(text)})()
    from flyte_agent_factory import _session_config

    _session_config._usage, _session_config._usage_loaded = {}, True
    _usage._ingest_subagent_usage(
        "a" + _gemini_turns.format_trailer([turn]), "dev", 0, timeline, engine="gemini"
    )
    return rows, _gemini_turns.format_row(turn)


@pytest.mark.parametrize(
    ("requested", "reported", "expected"),
    [
        ("", "", "model not reported by agy (requested: agy default)"),
        ("x", "", "model not reported by agy (requested: x)"),
        ("x", "x", "x"),
        ("a", "b", "MODEL MISMATCH: requested a, agy reported b"),
    ],
)
def test_the_worker_row_and_the_coordinator_row_describe_the_model_alike(
    monkeypatch, requested, reported, expected
):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", True)
    rows, coordinator = _worker_rows(requested, reported)
    figures = "; thinking low; 2.5s, 2 turns; tokens in 11 out 7 thinking 5 cached 3"
    assert rows == [f"gemini dev: {expected}{figures}"]
    assert coordinator == f"gemini turn: {expected}{figures}"
    assert ("MODEL MISMATCH" in rows[0]) is (requested != reported and bool(requested and reported))


def test_a_turn_that_is_not_a_success_says_so_with_the_requested_model():
    turn = _gemini_turns.build_record([], {"status": "ERROR"}, requested="neon", thinking="")
    assert _gemini_turns.format_row(turn).startswith(
        "gemini turn: model not reported by agy (requested: neon); status ERROR; thinking agy default;"
    )


def test_an_unwritable_ledger_is_logged_not_raised(tmp_path, capsys):
    _gemini_turns.append(tmp_path, {"status": "SUCCESS"})  # a directory cannot be opened for append
    assert "[usage] gemini turn not recorded: IsADirectoryError" in capsys.readouterr().err


AGY_REJECTS = (
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "shape = os.environ['SHAPE']\n"
    "if shape == 'error':\n"
    "    result = {'status': 'ERROR', 'error': {'message': 'model carbon is not available'}}\n"
    "    print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
    "elif shape == 'response':\n"
    "    result = {'status': 'ERROR', 'response': 'model carbon is not available'}\n"
    "    print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
    "elif shape == 'long':\n"
    "    key = 'AIza' + 'SyA1234567890abcdefghijklmnopqrstuv'\n"
    "    result = {'status': 'ERROR', 'error': 'x ' * 2000 + ' ' + key}\n"
    "    print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
    "else:\n"
    "    print('warming up', file=sys.stderr)\n"
    "    print('agy: model carbon is not available', file=sys.stderr)\n"
    "    print('', file=sys.stderr)\n"
    "    sys.exit(2)\n"
)


async def run_failing_turn(tmp_path, shape):
    cli = tmp_path / "agy-rejects"
    cli.write_text(AGY_REJECTS)
    cli.chmod(0o755)
    rows: list[str] = []
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "SHAPE": shape},
        command=str(cli),
        model="carbon",
        on_turn=rows.append,
    )
    assert await process.submit("Reply OK")
    assert await process.wait() != 0
    return process.turn_records[0], rows


@pytest.mark.parametrize("shape", ["error", "response", "stderr"])
@pytest.mark.asyncio
async def test_a_failed_turn_records_what_agy_said(tmp_path, shape):
    record, rows = await run_failing_turn(tmp_path, shape)
    assert "model carbon is not available" in record["agy_response"]
    assert "\n" not in record["agy_response"]
    assert record["requested_model"] == "carbon"
    assert "agy said: " in rows[0] and "model carbon is not available" in rows[0]
    assert record["status"] != "SUCCESS"
    ledger = (tmp_path / "state" / "gemini-turns.jsonl").read_text().splitlines()
    assert json.loads(ledger[0]) == record


@pytest.mark.asyncio
async def test_what_agy_said_is_bounded_and_redacted(tmp_path):
    record, _ = await run_failing_turn(tmp_path, "long")
    assert len(record["agy_response"]) <= _gemini_turns._RESPONSE_CHARS
    # Built by concatenation so the source holds no string shaped like a Google API key.
    secret = "AIza" + "SyA1234567890abcdefghijklmnopqrstuv"
    assert secret not in record["agy_response"]
    assert secret not in _gemini_turns.clean_response(f"bad key {secret}")


@pytest.mark.asyncio
async def test_a_successful_turn_has_no_agy_response(tmp_path, fake_agy):
    process, rows, _ = await run_turn(tmp_path, fake_agy, model="neon")
    assert process.turn_records[0]["agy_response"] == ""
    assert "agy said" not in rows[0]
    assert "status" not in _gemini_turns.build_usage_record(process.turn_records)


def test_a_failed_call_trailer_is_counted_and_its_row_shows_status_and_response(monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", True)
    turn = _gemini_turns.build_record(
        [], {"status": "ERROR"}, requested="carbon", thinking="", agy_response="model carbon is not available"
    )
    rec = _gemini_turns.build_usage_record([turn])
    assert rec["status"] == "ERROR" and rec["agy_response"] == "model carbon is not available"
    rows: list[tuple[str, str]] = []
    timeline = type("T", (), {"row": lambda self, icon, text: rows.append((icon, text))})()
    _usage._ingest_subagent_usage(
        "" + _gemini_turns.format_trailer([turn]), "dev", 0, timeline, engine="gemini"
    )
    assert _session_config._usage["dev@0"]["calls"] == 1
    assert _session_config._usage["dev@0"]["requested_models"] == ["carbon"]
    (_, text) = rows[0]
    assert "status ERROR" in text and "agy said: model carbon is not available" in text
