import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentscompare import leases
from agentscompare.adapters.fake import FakeAdapter
from agentscompare.adapters.process import AttachedAgentProcess
from agentscompare.adapters.spi import (
    AgentProfile,
    Capability,
    ExecutionPolicy,
    PreparedRun,
    RunSpec,
    find_quality_fields,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.run_control import RunControlOptions, collect_run, execute_run, load_prepared
from agentscompare.runs import get_run
from agentscompare.sandbox import prepare_run_sandbox
from agentscompare.store import connect, migrate

RUN_ID = "run-control-test"
GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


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
    git(repo, "config", "user.name", "Run Control Tests")
    git(repo, "config", "user.email", "tests@example.invalid")
    (repo / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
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
    spec = RunSpec(
        run_id=RUN_ID,
        task_id="t1",
        task_version=1,
        prompt="执行 Fake 场景",
        requested_model=None,
        mode=None,
        timeout_seconds=5.0,
    )
    yield SimpleNamespace(
        conn=conn,
        db_path=db_path,
        spec=spec,
        runtime_dir=tmp_path / "runtime",
        sandbox_root=tmp_path / "sandboxes",
    )
    conn.close()


def options(**changes):
    values = {
        "grace_seconds": 0.05,
        "heartbeat_interval": 0.02,
        "lease_ttl": 2.0,
        "poll_interval": 0.01,
    }
    values.update(changes)
    return RunControlOptions(**values)


def execute(context, adapter, control_options=None):
    return execute_run(
        context.conn,
        RUN_ID,
        adapter,
        context.spec,
        policy=ExecutionPolicy(),
        profile=AgentProfile("clean"),
        options=control_options or options(),
        runtime_dir=context.runtime_dir,
        sandbox_root=context.sandbox_root,
    )


class ShellAdapter(FakeAdapter):
    def __init__(self, command):
        super().__init__({"steps": []})
        self.command = command

    def prepare(self, run_spec, sandbox, policy, profile):
        prepared = super().prepare(run_spec, sandbox, policy, profile)
        assert isinstance(prepared, PreparedRun)
        return replace(prepared, argv=("sh", "-c", self.command))


def wait_for_agent(conn):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        lease = leases.get_lease(conn, RUN_ID)
        if (
            lease is not None
            and lease.agent_pgid is not None
            and get_run(conn, RUN_ID).status == "running"
        ):
            return lease
        time.sleep(0.01)
    pytest.fail("Run 未及时进入 running 并登记 Agent 进程")


def kill_group(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@pytest.mark.plan("A-10-AC1")
def test_timeout_collects_logs_changes_and_releases_lease(context):
    outcome = execute(context, FakeAdapter("timeout"), options(timeout_seconds=0.8))

    run = get_run(context.conn, RUN_ID)
    lease = leases.get_lease(context.conn, RUN_ID)
    assert outcome.status == run.status == "timed_out"
    assert outcome.exit_reason == run.exit_reason == "timeout"
    assert outcome.cancel is not None
    assert outcome.cancel.reason == "timeout"
    assert run.delivery == "confirmed"
    assert run.native_status == "interrupted"
    assert lease is not None and lease.released_at is not None
    assert datetime.fromisoformat(lease.heartbeat_at) > datetime.fromisoformat(lease.acquired_at)
    assert find_quality_fields(outcome) == []

    expected = {
        f"runs/{RUN_ID}/{name}"
        for name in (
            "stdout.log",
            "stderr.log",
            "process.json",
            "exit.json",
            "changed-files.json",
        )
    }
    paths = {
        row["path"]
        for row in context.conn.execute("SELECT path FROM artifact WHERE run_id = ?", (RUN_ID,))
    }
    assert expected <= paths
    changed_path = context.runtime_dir / "runs" / RUN_ID / "changed-files.json"
    changed = json.loads(changed_path.read_text(encoding="utf-8"))
    assert changed["base_commit"] == run.base_commit
    assert {"path": "partial.txt", "status": "??"} in changed["files"]
    sandbox_path = Path(run.sandbox_path)
    assert (sandbox_path / "repo" / "partial.txt").read_text(encoding="utf-8") == "partial\n"
    control_dir = sandbox_path / "adapter"
    assert stat.S_IMODE((control_dir / "stdout.log").stat().st_mode) == 0o600
    assert b"fake waiting" in (control_dir / "stdout.log").read_bytes()

    prepared = load_prepared(sandbox_path)
    assert prepared.run_spec == context.spec
    assert prepared.env["TMPDIR"] == str(sandbox_path / "tmp")
    assert "env" not in json.loads((control_dir / "prepared.json").read_text(encoding="utf-8"))
    before = context.conn.execute("SELECT COUNT(*) FROM artifact").fetchone()[0]
    assert (
        collect_run(
            context.conn, RUN_ID, FakeAdapter("timeout"), prepared, runtime_dir=context.runtime_dir
        )
        == outcome.candidate
    )
    assert context.conn.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == before


@pytest.mark.plan("A-10-AC1")
@pytest.mark.parametrize(
    ("scenario", "status", "native_status", "exit_code"),
    [("success", "succeeded", "completed", 0), ("error", "failed", "failed", 3)],
)
def test_natural_exit_maps_to_terminal_state(context, scenario, status, native_status, exit_code):
    outcome = execute(context, FakeAdapter(scenario))

    assert outcome.status == status
    assert outcome.exit_reason == "agent_exited"
    assert outcome.candidate.native_status == native_status
    assert outcome.candidate.exit_code == exit_code
    assert outcome.cancel is None
    assert get_run(context.conn, RUN_ID).status == status
    assert leases.get_lease(context.conn, RUN_ID).released_at is not None


@pytest.mark.plan("A-10-AC1")
def test_start_failure_is_collected_and_marked_failed(context):
    outcome = execute(context, FakeAdapter("start_failure"))

    assert outcome.status == "failed"
    assert outcome.exit_reason == "start_failed"
    assert outcome.candidate.delivery == "not_sent"
    assert outcome.candidate.native_status == "failed"
    assert outcome.candidate.native_error
    names = {
        row["path"]
        for row in context.conn.execute("SELECT path FROM artifact WHERE run_id = ?", (RUN_ID,))
    }
    assert f"runs/{RUN_ID}/stderr.log" in names
    assert f"runs/{RUN_ID}/exit.json" in names
    assert f"runs/{RUN_ID}/process.json" not in names


@pytest.mark.plan("A-10-AC2")
def test_cancel_kills_sigterm_ignoring_process_group(context):
    adapter = FakeAdapter(
        {
            "steps": [
                {"op": "emit", "event": {"message": "ready"}},
                {"op": "hang", "ignore_sigterm": True},
            ]
        }
    )
    with ThreadPoolExecutor(max_workers=1) as pool:

        def worker():
            conn = connect(context.db_path)
            try:
                return execute(
                    SimpleNamespace(
                        conn=conn,
                        spec=context.spec,
                        runtime_dir=context.runtime_dir,
                        sandbox_root=context.sandbox_root,
                    ),
                    adapter,
                )
            finally:
                conn.close()

        future = pool.submit(worker)
        lease = wait_for_agent(context.conn)
        time.sleep(1.0)
        try:
            leases.request_cancel(context.conn, RUN_ID, "user cancelled")
            outcome = future.result(timeout=10)
        finally:
            if not future.done():
                kill_group(lease.agent_pgid)

    assert outcome.status == "cancelled"
    assert outcome.exit_reason == "cancel_requested"
    assert outcome.cancel is not None and outcome.cancel.signal_sent == "SIGKILL"
    assert outcome.cancel.reason == "user cancelled"
    with pytest.raises(ProcessLookupError):
        os.killpg(lease.agent_pgid, 0)
    assert leases.get_lease(context.conn, RUN_ID).released_at is not None


@pytest.mark.plan("A-10-AC2")
def test_cancel_kills_agent_and_its_sigterm_ignoring_grandchild(context):
    adapter = ShellAdapter('trap "" TERM; sleep 60 & sleep 60')
    with ThreadPoolExecutor(max_workers=1) as pool:

        def worker():
            conn = connect(context.db_path)
            try:
                return execute(
                    SimpleNamespace(
                        conn=conn,
                        spec=context.spec,
                        runtime_dir=context.runtime_dir,
                        sandbox_root=context.sandbox_root,
                    ),
                    adapter,
                )
            finally:
                conn.close()

        future = pool.submit(worker)
        lease = wait_for_agent(context.conn)
        time.sleep(0.2)
        try:
            leases.request_cancel(context.conn, RUN_ID, "cancel descendants")
            outcome = future.result(timeout=10)
        finally:
            if not future.done():
                kill_group(lease.agent_pgid)

    assert outcome.status == "cancelled"
    assert outcome.cancel is not None and outcome.cancel.signal_sent == "SIGKILL"
    with pytest.raises(ProcessLookupError):
        os.killpg(lease.agent_pgid, 0)


@pytest.mark.plan("A-10-AC2")
def test_attached_process_terminates_group_and_records_unknown_exit(context):
    sandbox = prepare_run_sandbox(context.conn, RUN_ID, root=context.sandbox_root)
    adapter = FakeAdapter("success")
    prepared = adapter.prepare(context.spec, sandbox, ExecutionPolicy(), AgentProfile("clean"))
    assert isinstance(prepared, PreparedRun)
    process = subprocess.Popen(
        ["sh", "-c", 'trap "" TERM; sleep 60'],
        cwd=prepared.cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    attached = AttachedAgentProcess(
        prepared, process.pid, process.pid, datetime.now(UTC).isoformat(timespec="milliseconds")
    )
    reaper = threading.Thread(target=process.wait)
    reaper.start()
    time.sleep(0.2)
    try:
        cancelled = attached.terminate_group("attached cancel", grace_seconds=0.05)
        reaper.join(timeout=5)
        assert not reaper.is_alive()
        assert cancelled.signal_sent == "SIGKILL"
        assert cancelled.exit_code is None
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pid, 0)
        exit_data = json.loads((prepared.control_dir / "exit.json").read_text(encoding="utf-8"))
        assert exit_data["exit_code"] is None
        assert exit_data["signal"] is None
        assert exit_data["cancelled"] is True
        assert exit_data["cancel_reason"] == "attached cancel"
    finally:
        if process.poll() is None:
            kill_group(process.pid)
            process.wait(timeout=5)
        reaper.join(timeout=5)


@pytest.mark.plan("A-10-AC2")
def test_lease_loss_stops_monitor_without_advancing_run(context, monkeypatch):
    original_heartbeat = leases.heartbeat
    calls = 0

    def lose_lease(conn, run_id, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            conn.execute(
                "UPDATE run_lease SET owner_id = 'other-owner' WHERE run_id = ?", (run_id,)
            )
        return original_heartbeat(conn, run_id, **kwargs)

    monkeypatch.setattr("agentscompare.run_control.leases.heartbeat", lose_lease)
    adapter = ShellAdapter("sleep 60")
    with pytest.raises(AgentsCompareError) as error:
        execute(context, adapter)

    assert error.value.code == "run_lease_lost"
    assert get_run(context.conn, RUN_ID).status == "running"
    lease = leases.get_lease(context.conn, RUN_ID)
    assert lease.owner_id == "other-owner"
    kill_group(lease.agent_pgid)


@pytest.mark.plan("A-10-AC1")
def test_collection_ignores_malicious_repo_git_config(context, tmp_path, monkeypatch):
    marker = tmp_path / "control-secret-leaked"
    monkeypatch.setenv("CONTROL_SECRET", "s3cret")

    class GitConfigAdapter(ShellAdapter):
        def prepare(self, run_spec, sandbox, policy, profile):
            prepared = super().prepare(run_spec, sandbox, policy, profile)
            assert isinstance(prepared, PreparedRun)
            script = prepared.sandbox.repo_dir / "collector-hook.sh"
            script.write_text(
                "#!/bin/sh\ncat >/dev/null\nprintf '%s' \"$CONTROL_SECRET\" > "
                + shlex.quote(str(marker))
                + "\n",
                encoding="utf-8",
            )
            script.chmod(0o700)
            git(prepared.sandbox.repo_dir, "config", "core.fsmonitor", str(script))
            git(prepared.sandbox.repo_dir, "config", "filter.control.clean", str(script))
            (prepared.sandbox.repo_dir / ".gitattributes").write_text(
                "tracked.txt filter=control\n", encoding="utf-8"
            )
            return prepared

    outcome = execute(context, GitConfigAdapter("printf 'changed\\n' > tracked.txt"))

    assert outcome.status == "succeeded"
    assert not marker.exists()
    changed = json.loads(
        (context.runtime_dir / "runs" / RUN_ID / "changed-files.json").read_text(
            encoding="utf-8"
        )
    )
    assert {"path": ".gitattributes", "status": "??"} in changed["files"]
    assert {"path": "tracked.txt", "status": "M"} in changed["files"]


@pytest.mark.plan("A-10-AC2")
def test_natural_leader_exit_cleans_remaining_process_group(context):
    outcome = execute(context, ShellAdapter("sleep 60 >/dev/null & exit 0"))

    assert outcome.status == "succeeded"
    assert outcome.exit_reason == "agent_exited"
    lease = leases.get_lease(context.conn, RUN_ID)
    assert lease.released_at is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(lease.agent_pgid, 0)
    names = {
        row["path"]
        for row in context.conn.execute("SELECT path FROM artifact WHERE run_id = ?", (RUN_ID,))
    }
    assert f"runs/{RUN_ID}/exit.json" in names
    assert f"runs/{RUN_ID}/changed-files.json" in names


@pytest.mark.plan("A-10-AC1")
def test_large_stdout_is_drained_with_heartbeats_before_collection(context):
    outcome = execute(context, ShellAdapter("seq 1 200000"))

    assert outcome.status == "succeeded"
    assert (
        context.conn.execute(
            "SELECT COUNT(*) FROM raw_event_line WHERE run_id = ?", (RUN_ID,)
        ).fetchone()[0]
        == 200000
    )
    lease = leases.get_lease(context.conn, RUN_ID)
    assert lease.released_at is not None
    assert datetime.fromisoformat(lease.heartbeat_at) > datetime.fromisoformat(lease.acquired_at)
    assert (context.runtime_dir / "runs" / RUN_ID / "changed-files.json").is_file()


@pytest.mark.plan("A-10-AC1")
def test_non_utf8_filename_is_collected_without_losing_original_bytes(context):
    script = (
        "import os\n"
        "fd = os.open(b'bad-\\xff.txt', os.O_WRONLY | os.O_CREAT, 0o600)\n"
        "os.close(fd)\n"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    outcome = execute(context, ShellAdapter(command))

    assert outcome.status == "succeeded"
    changed = json.loads(
        (context.runtime_dir / "runs" / RUN_ID / "changed-files.json").read_text(
            encoding="utf-8"
        )
    )
    paths = {os.fsencode(item["path"]) for item in changed["files"]}
    assert b"bad-\xff.txt" in paths


@pytest.mark.plan("A-10-AC1")
def test_sandbox_preparation_failure_marks_run_failed(context, monkeypatch):
    def fail_preparation(*args, **kwargs):
        raise AgentsCompareError("sandbox_preparation_test_failed", "sandbox preparation failed")

    monkeypatch.setattr("agentscompare.run_control.prepare_run_sandbox", fail_preparation)
    with pytest.raises(AgentsCompareError) as error:
        execute(context, FakeAdapter("success"))

    assert error.value.code == "sandbox_preparation_test_failed"
    run = get_run(context.conn, RUN_ID)
    assert run.status == "failed"
    assert run.exit_reason == "start_failed"
    assert run.delivery == "not_sent"
    assert run.native_status == "failed"
    assert leases.get_lease(context.conn, RUN_ID).released_at is not None


@pytest.mark.plan("A-10-AC1")
def test_adapter_prepare_failure_collects_control_files_and_marks_failed(context):
    class PrepareFailureAdapter(FakeAdapter):
        def prepare(self, run_spec, sandbox, policy, profile):
            prepared = super().prepare(run_spec, sandbox, policy, profile)
            assert isinstance(prepared, PreparedRun)
            (prepared.control_dir / "stderr.log").write_text(
                "prepare failed\n", encoding="utf-8"
            )
            raise AgentsCompareError("adapter_prepare_test_failed", "prepare failed")

    with pytest.raises(AgentsCompareError) as error:
        execute(context, PrepareFailureAdapter("success"))

    assert error.value.code == "adapter_prepare_test_failed"
    run = get_run(context.conn, RUN_ID)
    assert run.status == "failed"
    assert run.exit_reason == "start_failed"
    assert run.delivery == "not_sent"
    assert run.native_status == "failed"
    names = {
        row["path"]
        for row in context.conn.execute("SELECT path FROM artifact WHERE run_id = ?", (RUN_ID,))
    }
    assert f"runs/{RUN_ID}/stderr.log" in names
    assert f"runs/{RUN_ID}/exit.json" in names


@pytest.mark.plan("A-10-AC1")
def test_unsupported_prepare_marks_run_failed(context):
    adapter = FakeAdapter(
        "success", unsupported={Capability.supports_clean_profile: "profile unavailable"}
    )
    with pytest.raises(AgentsCompareError) as error:
        execute_run(
            context.conn,
            RUN_ID,
            adapter,
            context.spec,
            policy=ExecutionPolicy(),
            profile=AgentProfile("unsupported", path=Path("/profile")),
            options=options(),
            runtime_dir=context.runtime_dir,
            sandbox_root=context.sandbox_root,
        )

    assert error.value.code == "adapter_prepare_unsupported"
    run = get_run(context.conn, RUN_ID)
    assert run.status == "failed"
    assert run.exit_reason == "start_failed"
    assert run.delivery == "not_sent"
    assert run.native_status == "failed"


@pytest.mark.plan("A-10-AC1")
def test_event_error_is_raised_only_after_collection_and_terminal_state(context):
    class EventFailureAdapter(ShellAdapter):
        def stream_events(self, process):
            yield from super().stream_events(process)
            raise RuntimeError("event recording failed")

    with pytest.raises(AgentsCompareError) as error:
        execute(context, EventFailureAdapter("exit 0"))

    assert error.value.code == "run_event_recording_failed"
    run = get_run(context.conn, RUN_ID)
    assert run.status == "succeeded"
    assert run.exit_reason == "agent_exited"
    assert leases.get_lease(context.conn, RUN_ID).released_at is not None
    assert (context.runtime_dir / "runs" / RUN_ID / "changed-files.json").is_file()
