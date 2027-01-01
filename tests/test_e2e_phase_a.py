import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentscompare.specs import check_spec

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "e2e"
SAMPLE_SPEC = ROOT / "tests" / "fixtures" / "sample-requirements" / "sample-duration.yaml"
TASK_IDS = ("T1-parse-duration", "T2-error-handling", "T3-cli")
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


def command_ok(env: dict[str, str], *args: str, timeout: float = 30) -> dict:
    proc = run_cli(env, "--json", *args, timeout=timeout)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    return payload["data"]


def git(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc


def main_repo_status(context) -> str:
    return git(
        context.repo,
        context.env,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
    ).stdout


@pytest.fixture
def e2e_context(tmp_path):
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
        cwd=ROOT,
        env=env,
        check=False,
        timeout=15,
    )
    assert generated.returncode == 0, generated.stderr or generated.stdout
    generated_payload = json.loads(generated.stdout)
    assert generated_payload["ok"] is True
    base_commit = git(repo, env, "rev-parse", "HEAD").stdout.strip()
    assert generated_payload["head"] == base_commit
    status_before = main_repo_status(SimpleNamespace(repo=repo, env=env))

    project = command_ok(env, "project", "add", str(repo))
    assert project["id"] == "sample-duration"
    assert project["base_commit"] == base_commit
    created = command_ok(env, "requirement", "create", str(SAMPLE_SPEC))
    assert created["requirement"]["id"] == "REQ-sample-duration"
    assert tuple(task["id"] for task in created["tasks"]) == TASK_IDS
    for task_id in TASK_IDS:
        approved = command_ok(env, "task", "approve", task_id, "--version", "1")
        assert approved["status"] == "ready"
        assert approved["previous_status"] == "draft"

    return SimpleNamespace(
        env=env,
        workspace=workspace,
        repo=repo,
        base_commit=base_commit,
        status_before=status_before,
        runtime_dir=runtime_dir,
        sandbox_root=sandbox_root,
        db_path=runtime_dir / "state.db",
    )


def wait_for_fake_waiting(context, run_id: str) -> dict:
    deadline = time.monotonic() + 15
    raw_events = context.runtime_dir / "runs" / run_id / "raw-events.jsonl"
    while time.monotonic() < deadline:
        conn = sqlite3.connect(context.db_path)
        conn.row_factory = sqlite3.Row
        try:
            run = conn.execute(
                "SELECT status, sandbox_path FROM run WHERE id = ?", (run_id,)
            ).fetchone()
            lease = conn.execute(
                "SELECT agent_pgid FROM run_lease WHERE run_id = ?", (run_id,)
            ).fetchone()
        finally:
            conn.close()
        assert run is not None
        if (
            run["status"] == "running"
            and run["sandbox_path"]
            and lease is not None
            and lease["agent_pgid"] is not None
            and raw_events.is_file()
            and "fake waiting" in raw_events.read_text(encoding="utf-8")
        ):
            return {
                "status": run["status"],
                "sandbox_path": run["sandbox_path"],
                "agent_pgid": lease["agent_pgid"],
            }
        if run["status"] in {"succeeded", "failed", "timed_out", "cancelled"}:
            pytest.fail(f"Run 未保持运行，当前状态为 {run['status']}")
        time.sleep(0.02)
    pytest.fail(f"Run {run_id} 未及时写出 fake waiting 事件")


def artifact_rows(context, run_id: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(context.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT path, sha256, size_bytes FROM artifact WHERE run_id = ? ORDER BY path",
            (run_id,),
        ).fetchall()
    finally:
        conn.close()


def process_exited(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    proc = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    state = proc.stdout.strip()
    return proc.returncode != 0 or not state or state.startswith("Z")


def wait_for_finalized_artifacts(context, run_id: str, worker_pid: int) -> list[sqlite3.Row]:
    deadline = time.monotonic() + 15
    finalize_path = f"runs/{run_id}/finalize.json"
    while time.monotonic() < deadline:
        rows = artifact_rows(context, run_id)
        if any(row["path"] == finalize_path for row in rows) and process_exited(worker_pid):
            return rows
        time.sleep(0.02)
    pytest.fail(f"Run {run_id} 的 finalize.json 未登记，或 worker {worker_pid} 未退出")


def cleanup_detached_run(context, run_id: str, worker_pid: int) -> None:
    try:
        run_cli(
            context.env,
            "--json",
            "run",
            "cancel",
            run_id,
            "--reason",
            "test failure cleanup",
            "--timeout",
            "5",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass

    conn = sqlite3.connect(context.db_path)
    try:
        lease = conn.execute(
            "SELECT agent_pgid FROM run_lease WHERE run_id = ?", (run_id,)
        ).fetchone()
        agent_pgid = None if lease is None else lease[0]
    except sqlite3.Error:
        agent_pgid = None
    finally:
        conn.close()

    if agent_pgid is not None:
        try:
            os.killpg(agent_pgid, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.kill(worker_pid, signal.SIGKILL)
    except OSError:
        pass


@pytest.mark.plan("A-17-AC1")
def test_fake_adapter_full_phase_a_flow_through_cli(e2e_context):
    started = command_ok(
        e2e_context.env,
        "run",
        "start",
        TASK_IDS[0],
        "--task-version",
        "1",
        "--agent",
        "fake",
        "--model",
        "fake-model",
        "--fake-scenario",
        str(FIXTURES / "fake-parse-duration.json"),
        "--timeout",
        "10",
        "--price-book",
        str(FIXTURES / "price-book.yaml"),
    )
    run_id = started["run_id"]
    assert started["task_id"] == TASK_IDS[0]
    assert started["task_version"] == 1
    assert started["status"] == "succeeded"
    assert started["delivery"] == "confirmed"
    assert started["native_status"] == "completed"
    assert started["usage_source"] == "reported"

    watched = command_ok(e2e_context.env, "run", "watch", run_id, "--timeout", "10")
    assert watched["status"] == "succeeded"
    assert watched["terminal"] is True
    assert watched["finalized"] is True
    assert watched["event_count"] >= 2
    assert watched["last_event_sequence"] == watched["event_count"]

    collected = command_ok(e2e_context.env, "run", "collect", run_id)
    assert collected["status"] == "succeeded"
    assert collected["recollected"] is True
    assert collected["candidate"]["patch_ref"] == f"runs/{run_id}/patch.diff"
    assert collected["candidate"]["agent_session_id"] == "fake-e2e-parse-duration"
    trace = collected["trace"]
    assert trace["task"] == {
        "id": TASK_IDS[0],
        "version": 1,
        "spec_hash": check_spec(SAMPLE_SPEC).task_hashes[TASK_IDS[0]],
    }
    assert trace["project"] == {"id": "sample-duration", "base_commit": e2e_context.base_commit}

    artifacts = {row["path"]: row for row in trace["artifacts"]}
    config_path = trace["config"]["path"]
    config_bytes = (e2e_context.runtime_dir / config_path).read_bytes()
    assert trace["config"]["sha256"] == hashlib.sha256(config_bytes).hexdigest()
    assert artifacts[config_path]["sha256"] == trace["config"]["sha256"]
    assert artifacts[config_path]["size_bytes"] == len(config_bytes)

    evidence_paths = {
        trace["events"]["raw_path"],
        trace["events"]["events_path"],
        f"runs/{run_id}/stdout.log",
        f"runs/{run_id}/stderr.log",
        f"runs/{run_id}/patch.diff",
    }
    assert evidence_paths <= artifacts.keys()
    assert (e2e_context.runtime_dir / trace["events"]["raw_path"]).stat().st_size > 0
    assert (e2e_context.runtime_dir / trace["events"]["events_path"]).stat().st_size > 0
    assert (e2e_context.runtime_dir / f"runs/{run_id}/stdout.log").stat().st_size > 0
    assert (e2e_context.runtime_dir / f"runs/{run_id}/stderr.log").is_file()

    patch = (e2e_context.runtime_dir / f"runs/{run_id}/patch.diff").read_text(encoding="utf-8")
    assert "diff --git a/sample_duration/parser.py b/sample_duration/parser.py" in patch
    assert "diff --git a/sample_duration/__init__.py b/sample_duration/__init__.py" in patch
    assert "+def parse_duration(text: str) -> int:" in patch
    assert "+from sample_duration.parser import parse_duration" in patch

    assert [(row["token_type"], row["quantity"]) for row in trace["usage"]] == [
        ("input", 120),
        ("output", 45),
    ]
    assert all(row["source"] == "reported" for row in trace["usage"])
    assert all(row["channel"] == "stream" for row in trace["usage"])
    assert all(row["parser_version"] == "fake-1" for row in trace["usage"])
    assert all(row["model"] == "fake-model" for row in trace["usage"])
    assert len(trace["cost_records"]) == 2
    assert [row["list_cost"] for row in trace["cost_records"]] == ["0.0012", "0.0009"]
    assert all(row["lifecycle_stage"] == "implementation" for row in trace["cost_records"])
    assert all(row["provider"] == "fake" for row in trace["cost_records"])
    assert all(row["price_book_version"] == "e2e-fake-2027.01" for row in trace["cost_records"])

    branch_name = collected["candidate"]["branch_name"]
    branches = git(
        e2e_context.repo,
        e2e_context.env,
        "for-each-ref",
        "--format=%(refname:strip=2)",
        "refs/heads",
    ).stdout.splitlines()
    assert branch_name
    assert branch_name not in branches
    assert main_repo_status(e2e_context) == e2e_context.status_before == ""
    assert git(e2e_context.repo, e2e_context.env, "rev-parse", "HEAD").stdout.strip() == (
        e2e_context.base_commit
    )


@pytest.mark.plan("A-17-AC3")
def test_detached_cancel_cleans_sandbox_process_group_and_preserves_evidence(e2e_context):
    started = command_ok(
        e2e_context.env,
        "run",
        "start",
        TASK_IDS[0],
        "--agent",
        "fake",
        "--fake-scenario",
        "timeout",
        "--timeout",
        "30",
        "--detach",
    )
    run_id = started["run_id"]
    worker_pid = started["worker_pid"]
    assert started["detached"] is True
    completed = False
    try:
        running = wait_for_fake_waiting(e2e_context, run_id)
        sandbox_path = Path(running["sandbox_path"])
        assert sandbox_path.is_dir()
        assert (sandbox_path / "repo" / "partial.txt").read_text(encoding="utf-8") == "partial\n"

        cancelled = command_ok(
            e2e_context.env,
            "run",
            "cancel",
            run_id,
            "--reason",
            "phase A cancellation evidence",
            "--timeout",
            "20",
        )
        assert cancelled == {
            "run_id": run_id,
            "status": "cancelled",
            "reason": "phase A cancellation evidence",
            "cancel_requested_at": cancelled["cancel_requested_at"],
            "waited": True,
            "finalized": True,
            "sandbox_removed": True,
        }
        assert cancelled["cancel_requested_at"]
        assert not sandbox_path.exists()
        assert not e2e_context.sandbox_root.exists() or not any(
            e2e_context.sandbox_root.iterdir()
        )
        with pytest.raises(ProcessLookupError):
            os.killpg(running["agent_pgid"], 0)

        run_dir = e2e_context.runtime_dir / "runs" / run_id
        expected_names = {
            "changed-files.json",
            "config.json",
            "events.jsonl",
            "exit.json",
            "finalize.json",
            "launch.json",
            "patch.diff",
            "prepared.json",
            "process.json",
            "raw-events.jsonl",
            "stderr.log",
            "stdout.log",
            "usage.jsonl",
        }
        rows = wait_for_finalized_artifacts(e2e_context, run_id, worker_pid)
        registered_paths = {row["path"] for row in rows}
        assert {f"runs/{run_id}/{name}" for name in expected_names} <= registered_paths
        for row in rows:
            path = e2e_context.runtime_dir / row["path"]
            assert path.is_file()
            content = path.read_bytes()
            assert hashlib.sha256(content).hexdigest() == row["sha256"]
            assert len(content) == row["size_bytes"]

        actual_files = {path for path in run_dir.rglob("*") if path.is_file()}
        registered_files = {e2e_context.runtime_dir / row["path"] for row in rows}
        worker_log = run_dir / "worker.log"
        assert worker_log in actual_files
        assert actual_files - {worker_log} == registered_files
        patch = (run_dir / "patch.diff").read_text(encoding="utf-8")
        assert "diff --git a/partial.txt b/partial.txt" in patch
        assert "+partial" in patch
        finalized = json.loads((run_dir / "finalize.json").read_text(encoding="utf-8"))
        assert finalized["status"] == "cancelled"
        assert finalized["sandbox_removed"] is True
        assert finalized["sandbox_removed_at"]
        completed = True
    finally:
        if not completed:
            cleanup_detached_run(e2e_context, run_id, worker_pid)
