import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def run_cli(env: dict[str, str], *args: str, timeout: float = 30):
    return subprocess.run(
        [sys.executable, "-m", "agentscompare", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        check=False,
        timeout=timeout,
    )


def json_result(proc, *, returncode: int = 0) -> dict:
    assert proc.returncode == returncode, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def command_ok(env: dict[str, str], *args: str) -> dict:
    payload = json_result(run_cli(env, "--json", *args))
    assert payload["ok"] is True
    return payload["data"]


@pytest.fixture
def cli_context(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "control").mkdir(parents=True)
    (workspace / "projects").mkdir()
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    runtime_dir = tmp_path / "runtime"
    sandbox_root = tmp_path / "sandboxes"
    home = tmp_path / "home"
    home.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("AGENTSCOMPARE_") and key not in GIT_ENV_VARS
    }
    env.update(
        {
            "AGENTSCOMPARE_WORKSPACE": str(workspace),
            "AGENTSCOMPARE_RUNTIME_DIR": str(runtime_dir),
            "AGENTSCOMPARE_SANDBOX_ROOT": str(sandbox_root),
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    repo = workspace / "projects" / "sample-duration"
    generated = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "make_sample_project.py"), "--dest", str(repo)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=15,
    )
    assert generated.returncode == 0, generated.stderr

    command_ok(env, "project", "add", str(repo))
    command_ok(
        env,
        "requirement",
        "create",
        str(ROOT / "tests" / "fixtures" / "sample-requirements" / "sample-duration.yaml"),
    )
    command_ok(env, "task", "approve", "T1-parse-duration", "--version", "1")
    return SimpleNamespace(
        env=env,
        workspace=workspace,
        runtime_dir=runtime_dir,
        sandbox_root=sandbox_root,
        db_path=runtime_dir / "state.db",
    )


def run_row(context, run_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(context.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
    finally:
        conn.close()


def wait_running(context, run_id: str) -> sqlite3.Row:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        row = run_row(context, run_id)
        if row["status"] == "running" and row["sandbox_path"]:
            return row
        time.sleep(0.02)
    pytest.fail(f"Run 未及时进入 running：{dict(run_row(context, run_id))}")


def write_fake_pricing(context) -> tuple[Path, Path]:
    scenario_path = context.workspace / "control" / "fake-scenario.json"
    scenario_path.write_text(
        json.dumps(
            {
                "session_id": "fake-cli-session",
                "steps": [
                    {"op": "write_file", "path": "hello.txt", "content": "hello\n"},
                    {"op": "emit", "event": {"message": "implemented"}},
                    {"op": "exit", "code": 0},
                ],
                "usage": [
                    {
                        "kind": "input",
                        "quantity": 100,
                        "unit": "token",
                        "model": "fake-model",
                    },
                    {
                        "kind": "output",
                        "quantity": "20",
                        "unit": "token",
                        "model": "fake-model",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    price_book = context.workspace / "control" / "fake-prices.yaml"
    price_book.write_text(
        """version: fake-cli-2027.01
effective_from: 2027-01-01
currency: USD
source: CLI test fixture
items:
  - provider: fake
    model: fake-model
    charge_type: usage
    unit: token
    per: 1000000
    prices:
      input: "10"
      output: "20"
""",
        encoding="utf-8",
    )
    return scenario_path, price_book


@pytest.mark.plan("A-17-AC1")
def test_run_start_and_collect_output_traceable_results(cli_context):
    scenario, price_book = write_fake_pricing(cli_context)

    started = command_ok(
        cli_context.env,
        "run",
        "start",
        "T1-parse-duration",
        "--task-version",
        "1",
        "--agent",
        "fake",
        "--model",
        "fake-model",
        "--fake-scenario",
        str(scenario),
        "--timeout",
        "10",
        "--price-book",
        str(price_book),
    )

    assert set(started) == {
        "run_id",
        "task_id",
        "task_version",
        "status",
        "exit_reason",
        "delivery",
        "native_status",
        "branch_name",
        "sandbox_path",
        "sandbox_removed",
        "usage_source",
        "trace",
    }
    assert started["task_id"] == "T1-parse-duration"
    assert started["task_version"] == 1
    assert started["status"] == "succeeded"
    assert started["exit_reason"] == "agent_exited"
    assert started["delivery"] == "confirmed"
    assert started["native_status"] == "completed"
    assert started["sandbox_removed"] is False
    assert started["usage_source"] == "reported"
    trace = started["trace"]
    assert trace["task"]["id"] == "T1-parse-duration"
    assert trace["task"]["version"] == 1
    assert trace["project"]["base_commit"] == run_row(
        cli_context, started["run_id"]
    )["base_commit"]
    assert trace["run"]["agent_session_id"] == "fake-cli-session"
    assert trace["events"]["count"] > 0
    assert len(trace["usage"]) == 2
    assert len(trace["cost_records"]) == 2
    artifact_paths = {item["path"] for item in trace["artifacts"]}
    assert {
        f"runs/{started['run_id']}/config.json",
        f"runs/{started['run_id']}/launch.json",
        f"runs/{started['run_id']}/raw-events.jsonl",
        f"runs/{started['run_id']}/events.jsonl",
        f"runs/{started['run_id']}/patch.diff",
        f"runs/{started['run_id']}/prepared.json",
        f"runs/{started['run_id']}/finalize.json",
    } <= artifact_paths

    collected = command_ok(cli_context.env, "run", "collect", started["run_id"])

    assert collected["run_id"] == started["run_id"]
    assert collected["status"] == "succeeded"
    assert collected["recollected"] is True
    assert collected["candidate"]["patch_ref"] == f"runs/{started['run_id']}/patch.diff"
    assert collected["candidate"]["agent_session_id"] == "fake-cli-session"
    assert collected["usage"]["usage_source"] == "reported"
    assert collected["trace"]["run"]["id"] == started["run_id"]
    assert len(collected["trace"]["cost_records"]) == 2


@pytest.mark.plan("A-17-AC1")
def test_detached_start_watch_and_text_events(cli_context):
    started = command_ok(
        cli_context.env,
        "run",
        "start",
        "T1-parse-duration",
        "--agent",
        "fake",
        "--timeout",
        "10",
        "--detach",
    )

    assert set(started) == {"run_id", "status", "detached", "worker_pid"}
    assert started["status"] == "created"
    assert started["detached"] is True
    assert started["worker_pid"] > 0
    worker_log = cli_context.runtime_dir / "runs" / started["run_id"] / "worker.log"
    assert worker_log.stat().st_mode & 0o777 == 0o600

    watched = command_ok(
        cli_context.env, "run", "watch", started["run_id"], "--timeout", "20"
    )

    assert watched == {
        "run_id": started["run_id"],
        "status": "succeeded",
        "exit_reason": "agent_exited",
        "terminal": True,
        "finalized": True,
        "event_count": watched["event_count"],
        "last_event_sequence": watched["last_event_sequence"],
        "cancel_requested_at": None,
        "owner_alive": watched["owner_alive"],
    }
    assert watched["event_count"] >= 2
    assert watched["last_event_sequence"] == watched["event_count"]

    text = run_cli(cli_context.env, "run", "watch", started["run_id"], "--timeout", "1")
    assert text.returncode == 0, text.stderr
    assert "#1 agent.raw_event" in text.stdout
    assert "status: succeeded" in text.stdout
    assert "finalized: True" in text.stdout


@pytest.mark.plan("A-17-AC3")
def test_detached_hang_watch_timeout_then_cancel_cleans_sandbox(cli_context):
    started = command_ok(
        cli_context.env,
        "run",
        "start",
        "T1-parse-duration",
        "--agent",
        "fake",
        "--fake-scenario",
        "timeout",
        "--timeout",
        "30",
        "--detach",
    )
    run_id = started["run_id"]
    running = wait_running(cli_context, run_id)

    timed_out = json_result(
        run_cli(cli_context.env, "--json", "run", "watch", run_id, "--timeout", "0.01"),
        returncode=1,
    )
    assert timed_out["ok"] is False
    assert timed_out["error"]["code"] == "run_watch_timeout"

    cancelled = command_ok(
        cli_context.env,
        "run",
        "cancel",
        run_id,
        "--reason",
        "CLI test cancellation",
        "--timeout",
        "20",
    )

    assert cancelled == {
        "run_id": run_id,
        "status": "cancelled",
        "reason": "CLI test cancellation",
        "cancel_requested_at": cancelled["cancel_requested_at"],
        "waited": True,
        "finalized": True,
        "sandbox_removed": True,
    }
    assert cancelled["cancel_requested_at"]
    assert not Path(running["sandbox_path"]).exists()
    artifact_dir = cli_context.runtime_dir / "runs" / run_id
    assert {
        "raw-events.jsonl",
        "events.jsonl",
        "stdout.log",
        "stderr.log",
        "patch.diff",
        "prepared.json",
        "finalize.json",
        "worker.log",
    } <= {path.name for path in artifact_dir.iterdir()}


@pytest.mark.plan("A-17-AC1")
def test_run_errors_use_structured_json_and_exit_one(cli_context):
    unknown = json_result(
        run_cli(cli_context.env, "--json", "run", "watch", "run_missing", "--no-wait"),
        returncode=1,
    )
    assert unknown["ok"] is False
    assert unknown["error"]["code"] == "run_not_found"

    missing_model = json_result(
        run_cli(
            cli_context.env,
            "--json",
            "run",
            "start",
            "T1-parse-duration",
            "--agent",
            "kimi",
        ),
        returncode=1,
    )
    assert missing_model["ok"] is False
    assert missing_model["error"]["code"] == "run_agent_invalid"


@pytest.mark.plan("A-17-AC1")
def test_run_help_lists_all_commands():
    proc = run_cli(os.environ.copy(), "run", "--help")

    assert proc.returncode == 0, proc.stderr
    for command in ("start", "watch", "cancel", "collect"):
        assert command in proc.stdout
