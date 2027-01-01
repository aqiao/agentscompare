import hashlib
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

import agentscompare.run_service as run_service_module
from agentscompare import leases
from agentscompare.adapters.fake import FakeAdapter
from agentscompare.errors import AgentsCompareError
from agentscompare.run_service import (
    StartOptions,
    collect,
    execute_and_finalize,
    finalize_run,
    prepare_start,
    request_run_cancel,
    run_trace,
    wait_finalized,
    watch_snapshot,
)
from agentscompare.runs import get_run
from agentscompare.store import connect, migrate

ROOT = Path(__file__).resolve().parents[1]
GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def context(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / "control").mkdir(parents=True)
    (workspace / "projects").mkdir()
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    runtime_dir = tmp_path / "runtime"
    sandbox_root = tmp_path / "sandboxes"
    monkeypatch.setenv("AGENTSCOMPARE_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_DIR", str(runtime_dir))
    monkeypatch.setenv("AGENTSCOMPARE_SANDBOX_ROOT", str(sandbox_root))

    repo = workspace / "projects" / "sample"
    generated = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "make_sample_project.py"),
            "--dest",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert generated.returncode == 0, generated.stderr
    base_commit = json.loads(generated.stdout)["head"]

    conn = connect(runtime_dir / "state.db")
    migrate(conn)
    conn.execute(
        "INSERT INTO project (id, name, repo_path, default_branch, created_at) "
        "VALUES ('p1', 'sample', 'projects/sample', 'main', '2027-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO requirement "
        "(id, version, project_id, title, spec_path, spec_hash, acceptance_spec, status, "
        "created_at) VALUES ('r1', 1, 'p1', 'R', 'r.yaml', 'h', '[]', 'active', "
        "'2027-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO task "
        "(id, version, requirement_id, requirement_version, title, goal, non_goals, "
        "base_commit, depends_on, acceptance_spec, verification_spec, interface_contract, "
        "task_class, size_class, comparison_grade, budget_spec, status, created_at) "
        "VALUES ('t1', 1, 'r1', 1, 'Implement greeting', 'Write a greeting', "
        "'[\"Do not change the CLI\"]', ?, '[]', '[\"hello.txt exists\"]', "
        "'{\"command\": \"test -f hello.txt\"}', '{\"path\": \"hello.txt\"}', "
        "'feature', 'S', 0, '{\"timeout_seconds\": 30}', 'ready', "
        "'2027-01-01T00:00:00Z')",
        (base_commit,),
    )
    yield SimpleNamespace(
        conn=conn,
        db_path=runtime_dir / "state.db",
        workspace=workspace,
        runtime_dir=runtime_dir,
        sandbox_root=sandbox_root,
        tmp_path=tmp_path,
    )
    conn.close()


def start(context, **changes):
    values = {"agent": "fake", "model": "fake-model", "timeout_seconds": 5.0}
    values.update(changes)
    return prepare_start(context.conn, "t1", StartOptions(**values))


def artifact_paths(context, run_id):
    return {
        row["path"]
        for row in context.conn.execute("SELECT path FROM artifact WHERE run_id = ?", (run_id,))
    }


@pytest.mark.plan("A-17-AC1")
def test_fake_run_produces_complete_traceable_evidence(context):
    scenario = {
        "session_id": "fake-session-1",
        "steps": [
            {"op": "write_file", "path": "hello.txt", "content": "hello\n"},
            {"op": "emit", "event": {"message": "implemented"}},
            {"op": "exit", "code": 0},
        ],
    }
    run = start(context, fake_scenario=scenario)

    result = execute_and_finalize(context.conn, run.id)

    assert result["status"] == "succeeded"
    assert result["exit_reason"] == "agent_exited"
    assert result["delivery"] == "confirmed"
    assert result["native_status"] == "completed"
    assert result["sandbox_removed"] is False
    expected = {
        "config.json",
        "launch.json",
        "raw-events.jsonl",
        "events.jsonl",
        "stdout.log",
        "stderr.log",
        "patch.diff",
        "changed-files.json",
        "usage.jsonl",
        "prepared.json",
        "finalize.json",
    }
    paths = artifact_paths(context, run.id)
    assert {f"runs/{run.id}/{name}" for name in expected} <= paths

    stored = get_run(context.conn, run.id)
    trace = result["trace"]
    assert trace == run_trace(context.conn, run.id)
    assert trace["run"]["id"] == stored.id
    assert trace["run"]["agent_session_id"] == stored.agent_session_id == "fake-session-1"
    assert trace["run"]["started_at"] == stored.started_at
    assert trace["run"]["ended_at"] == stored.ended_at
    assert trace["task"] == {
        "id": "t1",
        "version": 1,
        "spec_hash": stored.task_spec_hash,
    }
    assert trace["project"]["base_commit"] == stored.base_commit
    assert trace["config"]["sha256"] == stored.config_sha256
    template = ROOT / "src" / "agentscompare" / "prompts" / "implement_task.md"
    assert trace["config"]["prompt_template_hash"] == hashlib.sha256(
        template.read_bytes()
    ).hexdigest()
    assert trace["events"]["count"] > 0
    assert trace["sandbox"]["branch_name"] == stored.branch_name
    assert all(item["sha256"] and item["size_bytes"] >= 0 for item in trace["artifacts"])

    artifact_dir = context.runtime_dir / "runs" / run.id
    prepared = json.loads((artifact_dir / "prepared.json").read_text(encoding="utf-8"))
    assert "Implement greeting" in prepared["run_spec"]["prompt"]
    assert "hello.txt exists" in prepared["run_spec"]["prompt"]
    assert "Do not change the CLI" in prepared["run_spec"]["prompt"]
    launch = json.loads((artifact_dir / "launch.json").read_text(encoding="utf-8"))
    assert launch["fake_scenario"]["session_id"] == "fake-session-1"
    finalized = json.loads((artifact_dir / "finalize.json").read_text(encoding="utf-8"))
    assert finalized["usage_collected"] is True
    assert finalized["usage_error"] is None


def test_default_fake_usage_source_matches_start_and_collect(context):
    run = start(context)

    result = execute_and_finalize(context.conn, run.id)
    collected = collect(context.conn, run.id)

    assert result["usage_source"] == "reported"
    assert collected["recollected"] is True
    assert collected["usage"]["usage_source"] == result["usage_source"]


def test_custom_usage_and_price_book_create_cost_records(context):
    price_book = context.workspace / "control" / "fake-prices.yaml"
    price_book.write_text(
        """version: fake-2027.01
effective_from: 2027-01-01
currency: USD
source: test fixture
items:
  - provider: fake
    model: fake-model
    charge_type: usage
    unit: token
    per: 1000000
    prices:
      input: \"10\"
      output: \"20\"
""",
        encoding="utf-8",
    )
    scenario = {
        "steps": [{"op": "exit", "code": 0}],
        "usage": [
            {"kind": "input", "quantity": 100, "unit": "token", "model": "fake-model"},
            {"kind": "output", "quantity": "20", "unit": "token", "model": "fake-model"},
        ],
    }
    run = start(context, fake_scenario=scenario, price_book=price_book)

    result = execute_and_finalize(context.conn, run.id)

    assert result["usage_source"] == "reported"
    usage = context.conn.execute(
        "SELECT * FROM usage WHERE run_id = ? ORDER BY sequence", (run.id,)
    ).fetchall()
    assert [(row["token_type"], row["quantity"]) for row in usage] == [
        ("input", 100),
        ("output", 20),
    ]
    costs = context.conn.execute(
        "SELECT * FROM cost_record WHERE run_id = ? ORDER BY rowid", (run.id,)
    ).fetchall()
    assert [row["list_cost"] for row in costs] == ["0.001", "0.0004"]
    assert all(row["lifecycle_stage"] == "implementation" for row in costs)
    assert all(row["price_book_version"] == "fake-2027.01" for row in costs)
    assert result["trace"]["usage"] == [dict(row) for row in usage]
    assert result["trace"]["cost_records"] == [dict(row) for row in costs]


def test_collect_returns_records_when_preparation_failed(context, monkeypatch):
    class PrepareFailureAdapter(FakeAdapter):
        def prepare(self, run_spec, sandbox, policy, profile):
            raise RuntimeError("prepare failed")

    monkeypatch.setattr(
        run_service_module,
        "adapter_for_run",
        lambda conn, run: PrepareFailureAdapter("success"),
    )
    run = start(context)
    with pytest.raises(RuntimeError, match="prepare failed"):
        execute_and_finalize(context.conn, run.id)

    stored = get_run(context.conn, run.id)
    assert stored.status == "failed"
    assert Path(stored.sandbox_path).exists()
    collected = collect(context.conn, run.id)

    assert collected["status"] == "failed"
    assert collected["recollected"] is False
    assert collected["candidate"]["delivery"] == "not_sent"
    assert collected["candidate"]["native_status"] == "failed"
    assert collected["usage"]["usage_source"] == "unavailable"
    assert collected["trace"]["run"]["status"] == "failed"
    assert Path(stored.sandbox_path).exists()


@pytest.mark.plan("A-17-AC3")
def test_cross_connection_cancel_removes_sandbox_and_preserves_artifacts(context):
    scenario = {
        "steps": [
            {"op": "write_file", "path": "partial.txt", "content": "partial\n"},
            {"op": "emit", "event": {"message": "waiting"}},
            {"op": "hang"},
        ]
    }
    run = start(context, fake_scenario=scenario, timeout_seconds=30.0)

    def worker():
        conn = connect(context.db_path)
        try:
            return execute_and_finalize(conn, run.id)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            lease = leases.get_lease(context.conn, run.id)
            if get_run(context.conn, run.id).status == "running" and lease is not None:
                break
            time.sleep(0.01)
        else:
            future.cancel()
            pytest.fail("Run 未及时进入 running")

        cancel = request_run_cancel(context.conn, run.id, "test cancellation")
        assert cancel["status"] == "running"
        assert cancel["waited"] is False
        result = future.result(timeout=15)

    stored = get_run(context.conn, run.id)
    assert result["status"] == stored.status == "cancelled"
    assert result["exit_reason"] == "cancel_requested"
    assert result["sandbox_removed"] is True
    assert not Path(stored.sandbox_path).exists()
    artifact_dir = context.runtime_dir / "runs" / run.id
    finalized = json.loads((artifact_dir / "finalize.json").read_text(encoding="utf-8"))
    assert finalized["sandbox_removed"] is True
    assert finalized["sandbox_removed_at"] is not None
    assert finalized["usage_collected"] is True
    assert {
        f"runs/{run.id}/raw-events.jsonl",
        f"runs/{run.id}/events.jsonl",
        f"runs/{run.id}/stdout.log",
        f"runs/{run.id}/stderr.log",
        f"runs/{run.id}/patch.diff",
        f"runs/{run.id}/prepared.json",
        f"runs/{run.id}/finalize.json",
    } <= artifact_paths(context, run.id)

    before = artifact_paths(context, run.id)
    assert finalize_run(context.conn, run.id) == finalized
    assert artifact_paths(context, run.id) == before
    collected = collect(context.conn, run.id)
    assert collected["recollected"] is False
    assert collected["candidate"]["patch_ref"] == f"runs/{run.id}/patch.diff"
    assert collected["usage"]["usage_source"] == "reported"
    assert collected["trace"]["sandbox"]["removed"] is True


def test_cancel_rechecks_worker_lease_before_direct_cancellation(context, monkeypatch):
    run = start(
        context,
        fake_scenario={"steps": [{"op": "hang"}]},
        timeout_seconds=30.0,
    )
    cancel_checked = threading.Event()
    allow_cancel = threading.Event()
    original_get_lease = leases.get_lease
    cancel_thread_id = None
    checked = False

    def gated_get_lease(conn, run_id):
        nonlocal checked
        if threading.get_ident() == cancel_thread_id and not checked:
            checked = True
            cancel_checked.set()
            assert allow_cancel.wait(timeout=5)
        return original_get_lease(conn, run_id)

    def cancel():
        nonlocal cancel_thread_id
        cancel_thread_id = threading.get_ident()
        conn = connect(context.db_path)
        try:
            return request_run_cancel(conn, run.id, "race")
        finally:
            conn.close()

    def worker():
        conn = connect(context.db_path)
        try:
            return execute_and_finalize(conn, run.id)
        finally:
            conn.close()

    monkeypatch.setattr(leases, "get_lease", gated_get_lease)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancel_future = pool.submit(cancel)
            assert cancel_checked.wait(timeout=5)
            worker_future = pool.submit(worker)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                lease = original_get_lease(context.conn, run.id)
                if get_run(context.conn, run.id).status == "running" and lease is not None:
                    break
                time.sleep(0.01)
            else:
                allow_cancel.set()
                pytest.fail("Run 未及时进入 running")

            allow_cancel.set()
            cancel_future.result(timeout=5)
            result = worker_future.result(timeout=15)
    finally:
        allow_cancel.set()

    stored = get_run(context.conn, run.id)
    assert result["status"] == stored.status == "cancelled"
    assert result["sandbox_removed"] is True
    assert not Path(stored.sandbox_path).exists()


def test_created_run_cancels_directly_and_terminal_run_rejects_cancel(context):
    run = start(context)

    cancel = request_run_cancel(context.conn, run.id)

    assert cancel["status"] == "cancelled"
    assert cancel["finalized"] is True
    assert cancel["sandbox_removed"] is False
    assert get_run(context.conn, run.id).exit_reason == "cancel_requested"
    assert (context.runtime_dir / "runs" / run.id / "finalize.json").is_file()
    with pytest.raises(AgentsCompareError) as caught:
        request_run_cancel(context.conn, run.id)
    assert caught.value.code == "run_not_active"


def test_worker_executes_created_run(context):
    run = start(context)

    completed = subprocess.run(
        [sys.executable, "-m", "agentscompare.run_worker", run.id],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
        timeout=20,
    )

    assert completed.returncode == 0, completed.stderr
    assert get_run(context.conn, run.id).status == "succeeded"
    assert (context.runtime_dir / "runs" / run.id / "finalize.json").is_file()


def test_watch_collect_and_launch_validation(context):
    run = start(context)
    snapshot = watch_snapshot(context.conn, run.id)
    assert snapshot == {
        "run_id": run.id,
        "status": "created",
        "exit_reason": None,
        "terminal": False,
        "finalized": False,
        "event_count": 0,
        "last_event_sequence": 0,
        "cancel_requested_at": None,
        "owner_alive": None,
    }
    with pytest.raises(AgentsCompareError) as not_finished:
        collect(context.conn, run.id)
    assert not_finished.value.code == "run_not_finished"
    with pytest.raises(AgentsCompareError) as timeout:
        wait_finalized(lambda: connect(context.db_path), run.id, timeout=0, poll=0.001)
    assert timeout.value.code == "run_watch_timeout"

    (context.runtime_dir / "runs" / run.id / "launch.json").write_text(
        "not json", encoding="utf-8"
    )
    with pytest.raises(AgentsCompareError) as launch:
        execute_and_finalize(context.conn, run.id)
    assert launch.value.code == "run_launch_missing"


def test_start_option_errors_are_stable(context):
    with pytest.raises(AgentsCompareError) as agent:
        prepare_start(context.conn, "t1", StartOptions(agent="other"))
    assert agent.value.code == "run_agent_invalid"
    with pytest.raises(AgentsCompareError) as model:
        prepare_start(context.conn, "t1", StartOptions(agent="kimi"))
    assert model.value.code == "run_agent_invalid"
    with pytest.raises(AgentsCompareError) as scenario:
        start(context, fake_scenario="missing-scenario.json")
    assert scenario.value.code == "run_fake_scenario_invalid"


def test_stale_lease_cancel_reports_control_lost(context):
    run = start(context)
    leases.acquire_lease(context.conn, run.id, owner_id="stale-owner", ttl_seconds=0)
    time.sleep(0.002)

    with pytest.raises(AgentsCompareError) as caught:
        request_run_cancel(context.conn, run.id)

    assert caught.value.code == "run_control_lost"


def test_released_lease_cancel_reports_control_lost(context):
    run = start(context)
    leases.acquire_lease(context.conn, run.id, owner_id="released-owner")
    leases.release_lease(context.conn, run.id, owner_id="released-owner")

    with pytest.raises(AgentsCompareError) as caught:
        request_run_cancel(context.conn, run.id)

    assert caught.value.code == "run_control_lost"
    assert get_run(context.conn, run.id).status == "created"
