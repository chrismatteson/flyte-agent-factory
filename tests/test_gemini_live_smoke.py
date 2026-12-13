"""The live smoke script's sweep publishes redacted error text only."""

import importlib.util
import json
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

from flyte_agent_factory import _gemini_credentials

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "gemini_live_smoke.py"
# Built by concatenation so the source holds no string shaped like a token.
ACCESS = "ya29." + "a0AfB_access_token_value_0123456789"
REFRESH = "1//0" + "g_refresh_token_value_0123456789abcdef"


def load_script():
    spec = importlib.util.spec_from_file_location("gemini_live_smoke", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stage_login(tmp_path):
    """Stage the real login shape (words at the top, tokens nested) and return agy's environment."""
    login = {"auth_method": "subscription", "token": {"access_token": ACCESS, "refresh_token": REFRESH}}
    home = _gemini_credentials._stage_token(json.dumps(login).encode(), "subscription")
    return {"HOME": str(home), "PATH": os.environ["PATH"]}


def write_agy(tmp_path, body):
    agy = tmp_path / "agy"
    agy.write_text("#!/bin/sh\n" + body)
    agy.chmod(agy.stat().st_mode | stat.S_IXUSR)
    return agy


def test_the_main_turn_masks_the_diagnostic_tail_and_response(tmp_path):
    penv = stage_login(tmp_path)
    agy = write_agy(
        tmp_path,
        f"echo 'auth failed {REFRESH}, not on your subscription' >&2\n"
        f'echo \'{{"event": "result", "result": {{"status": "ERROR", "response": "{ACCESS}"}}}}\'\n'
        "exit 1\n",
    )
    try:
        module = load_script()
        from flyte_agent_factory import _gemini

        out = module.run_main_turn(str(agy), penv, str(tmp_path), _gemini, module.scrub_agy_text(penv))
    finally:
        shutil.rmtree(penv["HOME"])
    assert out["exit"] == 1
    assert "not on your subscription" in out["diagnostic_tail"]
    assert REFRESH not in out["diagnostic_tail"] and ACCESS not in out["response"]
    assert REFRESH not in json.dumps(out) and ACCESS not in json.dumps(out)


def test_a_failed_sweep_row_and_the_models_listing_are_masked(tmp_path):
    penv = stage_login(tmp_path)
    agy = write_agy(
        tmp_path,
        f'if [ "$1" = models ]; then echo "neon {ACCESS}"; exit 0; fi\n'
        f"echo 'unknown model, auth {REFRESH}' >&2\n"
        "exit 1\n",
    )
    parser = SimpleNamespace(_parse_stdout=lambda out: ([], ""), _result_of=lambda doc: None)
    try:
        module = load_script()
        result = module.sweep(
            str(agy), penv, str(tmp_path), ["m"], ["low"], parser, module.scrub_agy_text(penv)
        )
    finally:
        shutil.rmtree(penv["HOME"])
    [row] = result["sweep"]
    assert row["exit"] == 1
    assert "unknown model" in row["error"]
    assert REFRESH not in row["error"]
    assert result["agy_models"][0].startswith("neon") and ACCESS not in result["agy_models"][0]
