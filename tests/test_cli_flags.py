import os
import subprocess
import sys
from pathlib import Path

from config import check_config, get_version

ROOT = Path(__file__).parent.parent


def run_cli(*args, **env):
    full_env = {**os.environ, **env}
    return subprocess.run(
        [sys.executable, "jarvis.py", *args],
        cwd=ROOT,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_version_flag_prints_version_and_exits_zero():
    result = run_cli("--version")
    assert result.returncode == 0
    assert get_version() in result.stdout
    assert get_version() != "unknown"


def test_check_config_valid():
    ok, lines = check_config(api_key="test-key-value")
    assert ok
    assert any("preset:" in line and "(ok)" in line for line in lines)


def test_check_config_invalid_preset_and_fx():
    ok, lines = check_config(preset_id="no-such-preset", fx_mode="loud", api_key="test-key-value")
    assert not ok
    assert any("preset:" in line and "(invalid)" in line for line in lines)
    assert any("fx:" in line and "(invalid)" in line for line in lines)


def test_check_config_never_prints_the_key():
    secret = "super-secret-key-value"
    ok, lines = check_config(api_key=secret)
    assert ok
    assert secret not in "\n".join(lines)
    result = run_cli("--check-config", GEMINI_API_KEY=secret)
    assert result.returncode == 0
    assert secret not in result.stdout


def test_check_config_cli_exit_codes():
    good = run_cli("--check-config", GEMINI_API_KEY="test-key-value")
    assert good.returncode == 0
    bad = run_cli("--check-config", "--preset", "no-such-preset", GEMINI_API_KEY="test-key-value")
    assert bad.returncode == 1
    missing = run_cli("--check-config", GEMINI_API_KEY="")
    assert missing.returncode == 1
