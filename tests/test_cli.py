import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args: str, cwd: Path = ROOT, env_extra: dict[str, str] | None = None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTSCOMPARE_")}
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "agentscompare", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        check=False,
    )


@pytest.mark.plan("A-00-AC1")
def test_version_json_outputs_package_version():
    proc = run_cli("--version", "--json")

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload == {
        "ok": True,
        "data": {"name": "agentscompare", "version": version("agentscompare")},
    }


def test_version_text_output():
    proc = run_cli("--version")

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"agentscompare {version('agentscompare')}"


def test_business_error_in_json_mode_is_structured_and_nonzero(tmp_path):
    proc = run_cli("--json", "paths", cwd=tmp_path)

    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "workspace_not_found"


def test_usage_error_in_json_mode_is_structured_and_exit_2():
    proc = run_cli("--json", "no-such-command")

    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "usage_error"


def test_business_error_in_text_mode_goes_to_stderr(tmp_path):
    proc = run_cli("paths", cwd=tmp_path)

    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "[workspace_not_found]" in proc.stderr
