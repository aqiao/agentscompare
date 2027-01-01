import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentscompare import leases, recovery, run_control
from agentscompare.adapters.fake import FakeAdapter
from agentscompare.adapters.spi import AgentProfile, ExecutionPolicy, PreparedRun, RunSpec
from agentscompare.recovery import recover_runs
from agentscompare.run_control import RunControlOptions
from agentscompare.runs import get_run, transition_run
from agentscompare.sandbox import prepare_run_sandbox
from agentscompare.store import connect, migrate

RUN_ID = "run-recovery-test"
SECOND_RUN_ID = "run-recovery-test-2"
GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
CONTROLLER_SOURCE = """
import sys
from pathlib import Path

from agentscompare.adapters.fake import FakeAdapter
from agentscompare.adapters.spi import AgentProfile, ExecutionPolicy, RunSpec
from agentscompare.run_control import RunControlOptions, execute_run
from agentscompare.store import connect

path, runtime, sandboxes, run_id, timeout = sys.argv[1:]
conn = connect(Path(path))
spec = RunSpec(
    run_id=run_id,
    task_id="t1",
    task_version=1,
    prompt="执行 Fake 超时场景",
    requested_model=None,
    mode=None,
    timeout_seconds=float(timeout),
)
try:
    outcome = execute_run(
        conn,
        run_id,
        FakeAdapter("timeout"),
        spec,
        policy=ExecutionPolicy(),
        profile=AgentProfile("clean"),
        options=RunControlOptions(
            timeout_seconds=float(timeout),
            grace_seconds=0.05,
            heartbeat_interval=0.02,
            lease_ttl=5.0,
            poll_interval=0.01,
        ),
        owner_id="crashed-controller",
        runtime_dir=Path(runtime),
        sandbox_root=Path(sandboxes),
    )
    print(outcome.status, flush=True)
finally:
    conn.close()
"""


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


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
    monkeypatch.setenv("AGENTSCOMPARE_WORKSPACE", str(workspace))
    repo = workspace / "projects" / "source"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    git(repo, "config", "user.name", "Recovery Tests")
    git(repo, "config", "user.email", "tests@example.invalid")
    (repo / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    base_commit = git(repo, "rev-parse", "HEAD")

    db_path = tmp_path / "state.db"
    conn = connect(db_path)
    migrate(conn)
    conn.execute(
        "INSERT INTO project (id, name, repo_path, default_branch, created_at) "
        "VALUES ('p1', 'demo', 'projects/source', 'main', '2026-12-31T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO requirement "
        "(id, version, project_id, title, spec_path, spec_hash, acceptance_spec, status, "
        "created_at) VALUES ('r1', 1, 'p1', 'R', 'r.yaml', 'h', '[]', 'draft', "
        "'2026-12-31T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO task "
        "(id, version, requirement_id, requirement_version, title, goal, non_goals, "
        "base_commit, depends_on, acceptance_spec, verification_spec, task_class, "
        "size_class, comparison_grade, budget_spec, status, created_at) "
        "VALUES ('t1', 1, 'r1', 1, 'T', 'g', '[]', ?, '[]', '[]', '{}', "
        "'feature', 'S', 0, '{}', 'draft', '2026-12-31T00:00:00Z')",
        (base_commit,),
    )
    conn.execute(
        "INSERT INTO run "
        "(id, task_id, task_version, project_id, base_commit, agent_type, lifecycle_stage, "
        "isolation_level, status, created_at) "
        "VALUES (?, 't1', 1, 'p1', ?, 'fake', 'implementation', 'L1', 'created', "
        "'2026-12-31T00:00:00Z')",
        (RUN_ID, base_commit),
    )
    yield SimpleNamespace(
        conn=conn,
        db_path=db_path,
        runtime_dir=tmp_path / "runtime",
        sandbox_root=tmp_path / "sandboxes",
    )
    conn.close()


def insert_sibling_run(context, run_id=SECOND_RUN_ID):
    context.conn.execute(
        """
        INSERT INTO run (
            id, task_id, task_version, project_id, base_commit, agent_type,
            lifecycle_stage, isolation_level, status, created_at
        )
        SELECT ?, task_id, task_version, project_id, base_commit, agent_type,
               lifecycle_stage, isolation_level, 'created', created_at
        FROM run WHERE id = ?
        """,
        (run_id, RUN_ID),
    )


def options(**changes):
    values = {
        "grace_seconds": 0.05,
        "heartbeat_interval": 0.02,
        "lease_ttl": 5.0,
        "poll_interval": 0.01,
    }
    values.update(changes)
    return RunControlOptions(**values)


def launch_controller(context, timeout_seconds=30.0):
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            CONTROLLER_SOURCE,
            str(context.db_path),
            str(context.runtime_dir),
            str(context.sandbox_root),
            RUN_ID,
            str(timeout_seconds),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_for_running(context, controller):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        run = get_run(context.conn, RUN_ID)
        lease = leases.get_lease(context.conn, RUN_ID)
        if (
            run.status == "running"
            and lease is not None
            and lease.agent_pgid is not None
            and lease.control_dir is not None
            and (Path(lease.control_dir) / "process.json").is_file()
        ):
            return lease
        if controller.poll() is not None:
            stdout, stderr = controller.communicate()
            pytest.fail(f"控制进程提前退出：{controller.returncode}\n{stdout}\n{stderr}")
        time.sleep(0.01)
    pytest.fail("控制进程未及时进入 running")


def wait_for_raw_lines(context, count=1):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        actual = context.conn.execute(
            "SELECT COUNT(*) FROM raw_event_line WHERE run_id = ?", (RUN_ID,)
        ).fetchone()[0]
        if actual >= count:
            return actual
        time.sleep(0.01)
    pytest.fail("控制进程未及时记录 Fake stdout")


def stop_controller(controller):
    if controller.poll() is None:
        controller.kill()
    controller.wait(timeout=5)
    controller.communicate()


def kill_group(pgid):
    if pgid is None:
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def wait_for_group_exit(pgid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    pytest.fail(f"Agent 进程组未退出：{pgid}")


def cleanup(controller, pgid):
    if controller is not None:
        stop_controller(controller)
    kill_group(pgid)


def artifact_names(context):
    return {
        row["path"]
        for row in context.conn.execute("SELECT path FROM artifact WHERE run_id = ?", (RUN_ID,))
    }


class CountingAdapter(FakeAdapter):
    def __init__(self):
        super().__init__("timeout")
        self.start_calls = 0

    def start(self, prepared_run):
        self.start_calls += 1
        return super().start(prepared_run)


@pytest.fixture
def counting_factory():
    adapters = []

    def factory(agent_type):
        assert agent_type == "fake"
        adapter = CountingAdapter()
        adapters.append(adapter)
        return adapter

    return SimpleNamespace(factory=factory, adapters=adapters)


@pytest.mark.plan("A-10-AC3")
def test_recovery_resumes_existing_group_without_duplicate_writer(
    context, counting_factory
):
    controller = launch_controller(context)
    lease = None
    try:
        lease = wait_for_running(context, controller)
        original_pid = lease.agent_pid
        original_pgid = lease.agent_pgid
        original_process = json.loads(
            (Path(lease.control_dir) / "process.json").read_text(encoding="utf-8")
        )
        wait_for_raw_lines(context)
        stop_controller(controller)
        run_count = context.conn.execute("SELECT COUNT(*) FROM run").fetchone()[0]

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            adapter_factory=counting_factory.factory,
            options=options(),
            runtime_dir=context.runtime_dir,
            monitor=False,
        )

        assert [(item.run_id, item.previous_status, item.action) for item in decisions] == [
            (RUN_ID, "running", "resumed")
        ]
        recovered_lease = leases.get_lease(context.conn, RUN_ID)
        assert recovered_lease.owner_id == "recovery-controller"
        assert recovered_lease.released_at is None
        assert recovered_lease.agent_pid == original_pid
        assert recovered_lease.agent_pgid == original_pgid
        assert json.loads(
            (Path(recovered_lease.control_dir) / "process.json").read_text(encoding="utf-8")
        ) == original_process
        assert context.conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == run_count
        os.killpg(original_pgid, 0)

        leases.request_cancel(context.conn, RUN_ID, "cancel after restart")
        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            adapter_factory=counting_factory.factory,
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [item.action for item in decisions] == ["resumed"]
        run = get_run(context.conn, RUN_ID)
        assert run.status == "cancelled"
        assert run.exit_reason == "cancel_requested"
        assert run.native_status == "interrupted"
        assert leases.get_lease(context.conn, RUN_ID).released_at is not None
        assert context.conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == run_count
        assert len(counting_factory.adapters) == 1
        assert counting_factory.adapters[0].start_calls == 0
        assert {
            f"runs/{RUN_ID}/stdout.log",
            f"runs/{RUN_ID}/stderr.log",
            f"runs/{RUN_ID}/process.json",
            f"runs/{RUN_ID}/exit.json",
            f"runs/{RUN_ID}/changed-files.json",
        } <= artifact_names(context)
        stdout = (Path(recovered_lease.control_dir) / "stdout.log").read_bytes()
        raw_count = context.conn.execute(
            "SELECT COUNT(*) FROM raw_event_line WHERE run_id = ?", (RUN_ID,)
        ).fetchone()[0]
        assert raw_count == len(stdout.splitlines()) == 1
        with pytest.raises(ProcessLookupError):
            os.killpg(original_pgid, 0)
    finally:
        cleanup(controller, None if lease is None else lease.agent_pgid)


@pytest.mark.plan("A-10-AC3")
def test_recovery_resumes_group_after_group_leader_exits(context, counting_factory):
    leader_source = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])"
    )
    _adapter, prepared, process = prepare_process(
        context,
        "timeout",
        deadline_seconds=-1,
        argv=(sys.executable, "-c", leader_source),
    )
    pgid = process.pgid
    original_pid = process.pid
    try:
        assert process.wait(timeout=5) == 0
        with pytest.raises(ProcessLookupError):
            os.kill(original_pid, 0)
        os.killpg(pgid, 0)
        leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            adapter_factory=counting_factory.factory,
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [(item.previous_status, item.action) for item in decisions] == [
            ("running", "resumed")
        ]
        run = get_run(context.conn, RUN_ID)
        assert run.status == "timed_out"
        assert run.exit_reason == "timeout"
        process_data = json.loads(
            (prepared.control_dir / "process.json").read_text(encoding="utf-8")
        )
        assert process_data["pid"] == original_pid
        assert process_data["pgid"] == pgid
        assert counting_factory.adapters[0].start_calls == 0
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)
    finally:
        kill_group(pgid)
        if process.poll() is None:
            process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_marks_lost_agent_failed_and_collects(context, counting_factory):
    controller = launch_controller(context)
    lease = None
    try:
        lease = wait_for_running(context, controller)
        wait_for_raw_lines(context)
        stop_controller(controller)
        kill_group(lease.agent_pgid)
        wait_for_group_exit(lease.agent_pgid)

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            adapter_factory=counting_factory.factory,
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [(item.previous_status, item.action, item.reason) for item in decisions] == [
            ("running", "marked_failed", "agent_lost")
        ]
        run = get_run(context.conn, RUN_ID)
        assert run.status == "failed"
        assert run.exit_reason == "agent_lost"
        assert run.delivery == "confirmed"
        assert run.native_status == "unknown"
        assert leases.get_lease(context.conn, RUN_ID).released_at is not None
        assert {
            f"runs/{RUN_ID}/stdout.log",
            f"runs/{RUN_ID}/stderr.log",
            f"runs/{RUN_ID}/process.json",
            f"runs/{RUN_ID}/changed-files.json",
        } <= artifact_names(context)
        changed = json.loads(
            (context.runtime_dir / "runs" / RUN_ID / "changed-files.json").read_text(
                encoding="utf-8"
            )
        )
        files = {item["path"]: item for item in changed["files"]}
        assert files["partial.txt"]["status"] == "A"
        assert len(counting_factory.adapters) == 1
        assert counting_factory.adapters[0].start_calls == 0
    finally:
        cleanup(controller, None if lease is None else lease.agent_pgid)


@pytest.mark.plan("A-10-AC3")
def test_recovery_skips_live_owner_without_writing(context):
    leases.acquire_lease(context.conn, RUN_ID, owner_id="live-controller", ttl_seconds=60)
    before_run = dict(context.conn.execute("SELECT * FROM run WHERE id = ?", (RUN_ID,)).fetchone())
    before_lease = dict(leases.get_lease(context.conn, RUN_ID).__dict__)
    artifact_count = context.conn.execute("SELECT COUNT(*) FROM artifact").fetchone()[0]

    def unexpected_factory(agent_type):
        raise AssertionError("有效租约的 Run 不应创建 Adapter")

    decisions = recover_runs(
        context.conn,
        owner_id="recovery-controller",
        adapter_factory=unexpected_factory,
        options=options(),
        runtime_dir=context.runtime_dir,
    )

    assert [(item.action, item.reason) for item in decisions] == [
        ("skipped_live_owner", "lease_held")
    ]
    after_run = dict(context.conn.execute("SELECT * FROM run WHERE id = ?", (RUN_ID,)).fetchone())
    assert after_run == before_run
    assert leases.get_lease(context.conn, RUN_ID).__dict__ == before_lease
    assert context.conn.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == artifact_count


@pytest.mark.plan("A-10-AC3")
@pytest.mark.parametrize("status", ["created", "preparing"])
def test_recovery_marks_run_without_agent_control_lost(context, status):
    if status == "preparing":
        transition_run(context.conn, RUN_ID, "preparing")

    decisions = recover_runs(
        context.conn,
        owner_id="recovery-controller",
        options=options(),
        runtime_dir=context.runtime_dir,
    )

    assert [(item.previous_status, item.action, item.reason) for item in decisions] == [
        (status, "marked_failed", "control_lost")
    ]
    run = get_run(context.conn, RUN_ID)
    assert run.status == "failed"
    assert run.exit_reason == "control_lost"
    assert run.delivery == "not_sent"
    assert run.native_status == "failed"
    assert leases.get_lease(context.conn, RUN_ID).released_at is not None


def prepare_process(
    context,
    scenario,
    *,
    run_id=RUN_ID,
    track_process=True,
    deadline_seconds=30,
    argv=None,
):
    transition_run(context.conn, run_id, "preparing")
    sandbox = prepare_run_sandbox(context.conn, run_id, root=context.sandbox_root)
    adapter = FakeAdapter(scenario)
    prepared = adapter.prepare(
        RunSpec(run_id, "t1", 1, "prompt", None, None, 30.0),
        sandbox,
        ExecutionPolicy(),
        AgentProfile("clean"),
    )
    assert isinstance(prepared, PreparedRun)
    if argv is not None:
        prepared = replace(prepared, argv=argv)
    run_control._write_prepared(prepared)
    process = adapter.start(prepared)
    lease = leases.acquire_lease(context.conn, run_id, owner_id="crashed-controller")
    if track_process:
        leases.record_agent_process(
            context.conn,
            run_id,
            owner_id=lease.owner_id,
            agent_pid=process.pid,
            agent_pgid=process.pgid,
            control_dir=str(prepared.control_dir),
            deadline_at=(datetime.now(UTC) + timedelta(seconds=deadline_seconds)).isoformat(
                timespec="milliseconds"
            ),
        )
        transition_run(context.conn, run_id, "running")
    return adapter, prepared, process


@pytest.mark.plan("A-10-AC3")
def test_recovery_completes_collecting_from_existing_exit(context, counting_factory):
    _adapter, _prepared, process = prepare_process(context, "success")
    pgid = process.pgid
    try:
        assert process.wait(timeout=5) == 0
        transition_run(context.conn, RUN_ID, "collecting")
        leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            adapter_factory=counting_factory.factory,
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [(item.previous_status, item.action, item.reason) for item in decisions] == [
            ("collecting", "collected", "agent_exited")
        ]
        run = get_run(context.conn, RUN_ID)
        assert run.status == "succeeded"
        assert run.exit_reason == "agent_exited"
        assert run.native_status == "completed"
        assert {
            f"runs/{RUN_ID}/stdout.log",
            f"runs/{RUN_ID}/stderr.log",
            f"runs/{RUN_ID}/process.json",
            f"runs/{RUN_ID}/exit.json",
            f"runs/{RUN_ID}/changed-files.json",
        } <= artifact_names(context)
        assert counting_factory.adapters[0].start_calls == 0
    finally:
        kill_group(pgid)
        if process.poll() is None:
            process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_reports_process_metadata_mismatch_without_touching_group(context):
    _adapter, prepared, process = prepare_process(context, "timeout")
    pgid = process.pgid
    try:
        process_path = prepared.control_dir / "process.json"
        process_data = json.loads(process_path.read_text(encoding="utf-8"))
        process_data["pgid"] += 1
        process_path.write_text(json.dumps(process_data), encoding="utf-8")
        leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [(item.action, item.reason) for item in decisions] == [
            ("needs_attention", "process_metadata_mismatch")
        ]
        assert get_run(context.conn, RUN_ID).status == "running"
        assert leases.get_lease(context.conn, RUN_ID).released_at is not None
        os.killpg(pgid, 0)
    finally:
        kill_group(pgid)
        process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_collection_failure_finishes_run_and_continues(context):
    _adapter, prepared, process = prepare_process(context, "success")
    pgid = process.pgid
    try:
        assert process.wait(timeout=5) == 0
        transition_run(context.conn, RUN_ID, "collecting")
        leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")
        shutil.rmtree(prepared.sandbox.repo_dir / ".git")
        insert_sibling_run(context)

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        by_run = {item.run_id: item for item in decisions}
        assert (by_run[RUN_ID].action, by_run[RUN_ID].reason) == (
            "collected",
            "agent_exited;recovery_error=changed_files_failed",
        )
        assert (by_run[SECOND_RUN_ID].action, by_run[SECOND_RUN_ID].reason) == (
            "marked_failed",
            "control_lost",
        )
        assert get_run(context.conn, RUN_ID).status == "succeeded"
        assert get_run(context.conn, SECOND_RUN_ID).status == "failed"
        assert {
            f"runs/{RUN_ID}/stdout.log",
            f"runs/{RUN_ID}/stderr.log",
            f"runs/{RUN_ID}/process.json",
            f"runs/{RUN_ID}/exit.json",
        } <= artifact_names(context)
    finally:
        kill_group(pgid)
        process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_rereads_terminal_run_after_acquiring_lease(context, monkeypatch):
    original_acquire = leases.acquire_lease

    def finish_then_acquire(conn, run_id, *, owner_id, ttl_seconds=30.0):
        context.conn.execute(
            "UPDATE run SET delivery = 'not_sent', native_status = 'failed' WHERE id = ?",
            (run_id,),
        )
        transition_run(conn, run_id, "failed", exit_reason="control_lost")
        return original_acquire(conn, run_id, owner_id=owner_id, ttl_seconds=ttl_seconds)

    monkeypatch.setattr(leases, "acquire_lease", finish_then_acquire)

    decisions = recover_runs(
        context.conn,
        owner_id="recovery-controller",
        options=options(),
        runtime_dir=context.runtime_dir,
    )

    assert decisions == []
    run = get_run(context.conn, RUN_ID)
    assert run.status == "failed"
    assert run.exit_reason == "control_lost"
    assert leases.get_lease(context.conn, RUN_ID).released_at is not None


@pytest.mark.plan("A-10-AC3")
def test_recovery_heartbeats_during_remaining_scan(
    context, counting_factory, monkeypatch
):
    insert_sibling_run(context)
    _adapter, _prepared, process = prepare_process(context, "timeout")
    leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")
    initial_heartbeat = leases.get_lease(context.conn, RUN_ID).heartbeat_at
    second_scan_started = threading.Event()
    finish_second_scan = threading.Event()
    original_recover = recovery._recover_run

    def pause_second_scan(conn, run, *args, **kwargs):
        if run.id == SECOND_RUN_ID:
            second_scan_started.set()
            if not finish_second_scan.wait(timeout=5):
                raise AssertionError("测试未及时继续第二个 Run 的恢复")
        return original_recover(conn, run, *args, **kwargs)

    monkeypatch.setattr(recovery, "_recover_run", pause_second_scan)
    decisions = []
    errors = []

    def recover_in_thread():
        worker_conn = connect(context.db_path)
        try:
            decisions.extend(
                recover_runs(
                    worker_conn,
                    owner_id="recovery-controller",
                    adapter_factory=counting_factory.factory,
                    options=options(lease_ttl=0.1),
                    runtime_dir=context.runtime_dir,
                )
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            worker_conn.close()

    thread = threading.Thread(target=recover_in_thread)
    try:
        thread.start()
        assert second_scan_started.wait(timeout=5)
        time.sleep(0.2)
        recovered_lease = leases.get_lease(context.conn, RUN_ID)
        assert recovered_lease.owner_id == "recovery-controller"
        assert recovered_lease.released_at is None
        assert recovered_lease.heartbeat_at > initial_heartbeat
        assert get_run(context.conn, RUN_ID).status == "running"

        leases.request_cancel(context.conn, RUN_ID, "finish heartbeat scan test")
        finish_second_scan.set()
        while thread.is_alive():
            process.poll()
            thread.join(timeout=0.01)
        assert errors == []
        assert {item.run_id: item.action for item in decisions} == {
            RUN_ID: "resumed",
            SECOND_RUN_ID: "marked_failed",
        }
        assert get_run(context.conn, RUN_ID).status == "cancelled"
    finally:
        finish_second_scan.set()
        if thread.is_alive() and get_run(context.conn, RUN_ID).status == "running":
            leases.request_cancel(context.conn, RUN_ID, "clean up heartbeat scan test")
        while thread.is_alive():
            process.poll()
            thread.join(timeout=0.01)
        kill_group(process.pgid)
        process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_monitors_multiple_live_runs_concurrently(context, counting_factory):
    insert_sibling_run(context)
    _adapter, _prepared, first = prepare_process(context, "timeout")
    _adapter, _prepared, second = prepare_process(
        context, "timeout", run_id=SECOND_RUN_ID, deadline_seconds=-1
    )
    leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")
    leases.release_lease(context.conn, SECOND_RUN_ID, owner_id="crashed-controller")
    decisions = []
    errors = []

    def recover_in_thread():
        worker_conn = connect(context.db_path)
        try:
            decisions.extend(
                recover_runs(
                    worker_conn,
                    owner_id="recovery-controller",
                    adapter_factory=counting_factory.factory,
                    options=options(),
                    runtime_dir=context.runtime_dir,
                )
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            worker_conn.close()

    thread = threading.Thread(target=recover_in_thread)
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            first.poll()
            second.poll()
            if get_run(context.conn, SECOND_RUN_ID).status == "timed_out":
                break
            if not thread.is_alive():
                break
            time.sleep(0.01)
        assert get_run(context.conn, SECOND_RUN_ID).status == "timed_out"
        assert get_run(context.conn, RUN_ID).status == "running"

        leases.request_cancel(context.conn, RUN_ID, "finish concurrent recovery test")
        while thread.is_alive():
            first.poll()
            second.poll()
            thread.join(timeout=0.01)
        assert not thread.is_alive()
        assert errors == []
        assert {item.run_id: item.action for item in decisions} == {
            RUN_ID: "resumed",
            SECOND_RUN_ID: "resumed",
        }
        assert get_run(context.conn, RUN_ID).status == "cancelled"
        assert get_run(context.conn, SECOND_RUN_ID).exit_reason == "timeout"
        assert context.conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 2
        assert len(counting_factory.adapters) == 2
        assert all(adapter.start_calls == 0 for adapter in counting_factory.adapters)
    finally:
        if thread.is_alive() and get_run(context.conn, RUN_ID).status == "running":
            leases.request_cancel(context.conn, RUN_ID, "clean up concurrent recovery test")
        while thread.is_alive():
            first.poll()
            second.poll()
            thread.join(timeout=0.01)
        for process in (first, second):
            kill_group(process.pgid)
            process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_reports_live_untracked_preparing_process(context):
    _adapter, _prepared, process = prepare_process(
        context, "timeout", track_process=False
    )
    pgid = process.pgid
    try:
        leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [(item.action, item.reason) for item in decisions] == [
            ("needs_attention", "agent_process_untracked")
        ]
        assert get_run(context.conn, RUN_ID).status == "preparing"
        os.killpg(pgid, 0)
    finally:
        kill_group(pgid)
        process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_collects_dead_untracked_preparing_process(context, counting_factory):
    _adapter, _prepared, process = prepare_process(
        context, "timeout", track_process=False
    )
    pgid = process.pgid
    try:
        kill_group(pgid)
        process.wait(timeout=5)
        wait_for_group_exit(pgid)
        leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            adapter_factory=counting_factory.factory,
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [(item.action, item.reason) for item in decisions] == [
            ("marked_failed", "control_lost")
        ]
        run = get_run(context.conn, RUN_ID)
        assert run.status == "failed"
        assert run.exit_reason == "control_lost"
        assert run.started_at is None
        assert {
            f"runs/{RUN_ID}/stdout.log",
            f"runs/{RUN_ID}/stderr.log",
            f"runs/{RUN_ID}/process.json",
            f"runs/{RUN_ID}/changed-files.json",
        } <= artifact_names(context)
        assert counting_factory.adapters[0].start_calls == 0
    finally:
        kill_group(pgid)
        process.wait(timeout=5)


@pytest.mark.plan("A-10-AC3")
def test_recovery_rejects_stale_remote_owner(context):
    leases.acquire_lease(context.conn, RUN_ID, owner_id="remote-controller")
    context.conn.execute(
        "UPDATE run_lease SET owner_host = 'other-host', expires_at = ? WHERE run_id = ?",
        ("2000-01-01T00:00:00.000+00:00", RUN_ID),
    )
    before = dict(context.conn.execute("SELECT * FROM run WHERE id = ?", (RUN_ID,)).fetchone())

    decisions = recover_runs(
        context.conn,
        owner_id="recovery-controller",
        options=options(),
        runtime_dir=context.runtime_dir,
    )

    assert [(item.action, item.reason) for item in decisions] == [
        ("needs_attention", "agent_owner_remote")
    ]
    after = dict(context.conn.execute("SELECT * FROM run WHERE id = ?", (RUN_ID,)).fetchone())
    assert after == before
    assert leases.get_lease(context.conn, RUN_ID).owner_id == "remote-controller"


@pytest.mark.plan("A-10-AC3")
def test_recovery_rejects_process_start_mismatch(context):
    _adapter, prepared, process = prepare_process(context, "timeout")
    pgid = process.pgid
    try:
        process_path = prepared.control_dir / "process.json"
        process_data = json.loads(process_path.read_text(encoding="utf-8"))
        process_data["started_at"] = "2000-01-01T00:00:00.000+00:00"
        process_path.write_text(json.dumps(process_data), encoding="utf-8")
        leases.release_lease(context.conn, RUN_ID, owner_id="crashed-controller")

        decisions = recover_runs(
            context.conn,
            owner_id="recovery-controller",
            options=options(),
            runtime_dir=context.runtime_dir,
        )

        assert [(item.action, item.reason) for item in decisions] == [
            ("needs_attention", "process_start_mismatch")
        ]
        assert get_run(context.conn, RUN_ID).status == "running"
        os.killpg(pgid, 0)
    finally:
        kill_group(pgid)
        process.wait(timeout=5)
