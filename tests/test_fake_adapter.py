import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from agentscompare.adapters.fake import SCENARIOS, FakeAdapter, FakeScenario
from agentscompare.adapters.spi import (
    AgentCostReport,
    AgentProfile,
    Capability,
    ExecutionPolicy,
    PreparedRun,
    RunSpec,
    Unsupported,
    UsageRecord,
    UsageRecords,
    find_quality_fields,
    get_adapter,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.events import EventRecorder
from agentscompare.sandbox import create_sandbox
from agentscompare.store import connect, migrate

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
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "projects").mkdir(parents=True)
    return root


@pytest.fixture
def sandbox_root(tmp_path, workspace):
    return tmp_path / "sandboxes"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def source_repo(workspace):
    path = workspace / "projects" / "source"
    result = subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    git(path, "config", "user.name", "Fake Adapter Tests")
    git(path, "config", "user.email", "tests@example.invalid")
    (path / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-m", "baseline")
    return path


@pytest.fixture
def sandbox(source_repo, sandbox_root):
    base = git(source_repo, "rev-parse", "HEAD")
    return create_sandbox(source_repo, base, root=sandbox_root)


def run_spec(**overrides) -> RunSpec:
    values = {
        "run_id": "run-test",
        "task_id": "task-test",
        "task_version": 1,
        "prompt": "执行 Fake 场景",
        "requested_model": None,
        "mode": None,
        "timeout_seconds": 3.0,
    }
    values.update(overrides)
    return RunSpec(**values)


def prepare(adapter: FakeAdapter, sandbox, **kwargs) -> PreparedRun:
    prepared = adapter.prepare(
        kwargs.pop("run_spec", run_spec()),
        sandbox,
        kwargs.pop("policy", ExecutionPolicy()),
        kwargs.pop("profile", AgentProfile("clean")),
        **kwargs,
    )
    assert isinstance(prepared, PreparedRun)
    return prepared


def insert_run(conn, run_id="run-test"):
    conn.execute(
        "INSERT INTO project (id, name, repo_path, default_branch, created_at) "
        "VALUES ('p1', 'demo', '/x/p1', 'main', '2026-12-16T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO requirement "
        "(id, version, project_id, title, spec_path, spec_hash, acceptance_spec, status, "
        "created_at) "
        "VALUES ('r1', 1, 'p1', 'R', 'r.yaml', 'h', '[]', 'draft', "
        "'2026-12-16T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO task "
        "(id, version, requirement_id, requirement_version, title, goal, non_goals, "
        "base_commit, depends_on, acceptance_spec, verification_spec, task_class, "
        "size_class, comparison_grade, budget_spec, status, created_at) "
        "VALUES ('t1', 1, 'r1', 1, 'T', 'g', '[]', 'abc', '[]', '[]', '{}', "
        "'feature', 'S', 0, '{}', 'draft', '2026-12-16T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO run "
        "(id, task_id, task_version, project_id, base_commit, agent_type, lifecycle_stage, "
        "isolation_level, status, created_at) "
        "VALUES (?, 't1', 1, 'p1', 'abc', 'fake', 'implementation', 'L1', 'created', "
        "'2026-12-16T00:00:00Z')",
        (run_id,),
    )


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "state.db")
    migrate(conn)
    insert_run(conn)
    yield conn
    conn.close()


@pytest.mark.plan("A-09-AC1")
def test_scenario_accepts_every_operation_and_normalizes_defaults():
    scenario = FakeScenario.from_dict(
        {
            "session_id": "session-test",
            "steps": [
                {"op": "write_file", "path": "nested/file.txt", "content": "内容"},
                {"op": "delete_file", "path": "old.txt"},
                {"op": "emit", "event": {"value": 1}},
                {"op": "emit_raw", "line": "raw"},
                {"op": "stderr", "line": "warning"},
                {"op": "sleep", "seconds": 0},
                {"op": "hang"},
                {"op": "exit", "code": 0},
            ],
            "usage": [
                {
                    "unit": "token",
                    "kind": "input_tokens",
                    "quantity": 12,
                    "model": "fake-model",
                    "source_ref": "fake-ref",
                }
            ],
        }
    )

    assert scenario.session_id == "session-test"
    assert len(scenario.steps) == 8
    assert scenario.steps[6]["ignore_sigterm"] is False
    assert scenario.usage == (
        UsageRecord("stream", "token", "input_tokens", 12, "fake-model", "fake-ref", "fake-1"),
    )
    assert scenario.to_dict()["start_failure"] is False


@pytest.mark.plan("A-09-AC1")
@pytest.mark.parametrize(
    "scenario",
    [
        None,
        {},
        {"steps": {}},
        {"steps": [{"op": "unknown"}]},
        {"steps": [{"op": "write_file", "path": "a.txt"}]},
        {"steps": [{"op": "write_file", "path": "a.txt", "content": 1}]},
        {"steps": [{"op": "delete_file", "path": "/tmp/outside"}]},
        {"steps": [{"op": "write_file", "path": "../outside", "content": "x"}]},
        {"steps": [{"op": "write_file", "path": "a/../../outside", "content": "x"}]},
        {"steps": [{"op": "emit", "event": []}]},
        {"steps": [{"op": "emit"}]},
        {"steps": [{"op": "emit_raw", "line": 1}]},
        {"steps": [{"op": "stderr", "line": "two\nlines"}]},
        {"steps": [{"op": "sleep", "seconds": -1}]},
        {"steps": [{"op": "sleep", "seconds": True}]},
        {"steps": [{"op": "sleep", "seconds": float("nan")}]},
        {"steps": [{"op": "hang", "ignore_sigterm": "yes"}]},
        {"steps": [{"op": "exit", "code": "3"}]},
        {"steps": [{"op": "exit", "code": 0, "extra": True}]},
        {"steps": [], "session_id": 1},
        {"steps": [], "start_failure": 1},
        {"steps": [], "usage": {}},
        {"steps": [], "usage": [{"unit": "unknown", "kind": "input", "quantity": 1}]},
        {"steps": [], "usage": [{"unit": [], "kind": "input", "quantity": 1}]},
        {"steps": [], "usage": [{"unit": {}, "kind": "input", "quantity": 1}]},
        {"steps": [], "usage": [{"unit": "credit", "kind": "credits", "quantity": 1}]},
        {"steps": [], "usage": [{"unit": "quota_pct", "kind": "quota", "quantity": 1}]},
        {"steps": [{"op": "write_file", "path": "a.txt", "content": "\ud800"}]},
        {"steps": [{"op": "emit_raw", "line": "\ud800"}]},
        {"steps": [{"op": "stderr", "line": "\ud800"}]},
        {"steps": [{"op": "emit", "event": {"message": "\ud800"}}]},
        {"steps": [], "session_id": "\ud800"},
        {"steps": [], "extra": True},
    ],
)
def test_invalid_scenarios_have_stable_error(scenario):
    with pytest.raises(AgentsCompareError) as error:
        FakeScenario.from_dict(scenario)

    assert error.value.code == "fake_scenario_invalid"


@pytest.mark.plan("A-09-AC1")
def test_prepare_rejects_symlink_escape_before_writing_control_dir(sandbox, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (sandbox.repo_dir / "link").symlink_to(outside, target_is_directory=True)
    adapter = FakeAdapter(
        {"steps": [{"op": "write_file", "path": "link/escaped.txt", "content": "x"}]}
    )

    with pytest.raises(AgentsCompareError) as error:
        adapter.prepare(run_spec(), sandbox, ExecutionPolicy(), AgentProfile("clean"))

    assert error.value.code == "fake_scenario_invalid"
    assert error.value.details == {"path": "link/escaped.txt", "step": 0}
    assert not (outside / "escaped.txt").exists()
    assert not (sandbox.path / "adapter").exists()


@pytest.mark.plan("A-09-AC1")
def test_prepare_writes_only_control_dir_and_preserves_execution_inputs(sandbox, monkeypatch):
    before = git(sandbox.repo_dir, "status", "--porcelain")
    adapter = FakeAdapter({"session_id": "session-test", "steps": []})
    monkeypatch.setenv("GIT_DIR", str(sandbox.repo_dir / ".git"))

    prepared = prepare(adapter, sandbox)
    monkeypatch.delenv("GIT_DIR")

    assert prepared.adapter_name == "fake"
    assert prepared.adapter_version == "1"
    assert prepared.cwd == sandbox.repo_dir
    assert prepared.control_dir == sandbox.path / "adapter"
    assert stat.S_IMODE(prepared.control_dir.stat().st_mode) == 0o700
    assert prepared.env["TMPDIR"] == str(sandbox.tmp_dir)
    assert all(name not in prepared.env for name in GIT_ENV_VARS)
    assert prepared.argv == (
        sys.executable,
        "-m",
        "agentscompare.adapters.fake_agent",
        str(prepared.control_dir / "scenario.json"),
    )
    assert prepared.converter_name == "generic-jsonl"
    assert prepared.state == {"session_id": "session-test"}
    scenario_path = prepared.control_dir / "scenario.json"
    assert stat.S_IMODE(scenario_path.stat().st_mode) == 0o600
    assert json.loads(scenario_path.read_text(encoding="utf-8"))["session_id"] == "session-test"
    assert not (prepared.control_dir / "process.json").exists()
    assert git(sandbox.repo_dir, "status", "--porcelain") == before


@pytest.mark.plan("A-09-AC1")
def test_start_failure_prepare_uses_missing_executable(sandbox):
    prepared = prepare(FakeAdapter("start_failure"), sandbox)

    assert prepared.argv[0] == str(prepared.control_dir / "missing-fake-agent")
    assert not Path(prepared.argv[0]).exists()
    assert prepared.argv[1:] == (
        "-m",
        "agentscompare.adapters.fake_agent",
        str(prepared.control_dir / "scenario.json"),
    )


@pytest.mark.plan("A-09-AC2")
@pytest.mark.parametrize(
    ("capability", "run_spec_override", "policy", "profile"),
    [
        (
            Capability.supports_model_selection,
            {"requested_model": "model"},
            ExecutionPolicy(),
            AgentProfile("clean"),
        ),
        (
            Capability.supports_plan_mode,
            {"mode": "plan"},
            ExecutionPolicy(),
            AgentProfile("clean"),
        ),
        (
            Capability.supports_read_only_mode,
            {},
            ExecutionPolicy(read_only=True),
            AgentProfile("clean"),
        ),
        (
            Capability.supports_permission_policy,
            {},
            ExecutionPolicy(permission_policy={"rule": "value"}),
            AgentProfile("clean"),
        ),
        (
            Capability.supports_clean_profile,
            {},
            ExecutionPolicy(),
            AgentProfile("clean", path=Path("/profile")),
        ),
    ],
)
def test_prepare_returns_the_declared_unsupported_status(
    sandbox, capability, run_spec_override, policy, profile
):
    adapter = FakeAdapter("success", unsupported={capability: "测试原因"})

    result = adapter.prepare(run_spec(**run_spec_override), sandbox, policy, profile)

    assert result is adapter.capabilities().query(capability)
    assert result == Unsupported(capability, "测试原因")
    assert not (sandbox.path / "adapter").exists()


@pytest.mark.plan("A-09-AC1")
@pytest.mark.plan("A-09-AC3")
def test_success_scenario_runs_events_and_collects_result(sandbox):
    adapter = FakeAdapter({**SCENARIOS["success"], "session_id": "session-test"})
    prepared = prepare(adapter, sandbox)
    process = adapter.start(prepared)

    events = list(adapter.stream_events(process))

    assert process.wait(timeout=3) == 0
    assert (sandbox.repo_dir / "hello.txt").read_text(encoding="utf-8") == "hello\n"
    assert len(events) == 2
    assert all(event.data.startswith(b'{"message":') for event in events)
    result = adapter.collect(prepared)
    assert result.delivery == "confirmed"
    assert result.native_status == "completed"
    assert result.exit_code == 0
    assert result.agent_session_id == "session-test"
    assert result.workspace_dir == sandbox.repo_dir
    assert result.patch_ref is None
    assert find_quality_fields(result) == []
    assert find_quality_fields(result.to_dict()) == []


@pytest.mark.plan("A-09-AC1")
def test_error_scenario_preserves_native_failure_and_stderr(sandbox):
    adapter = FakeAdapter("error")
    prepared = prepare(adapter, sandbox)
    process = adapter.start(prepared)

    events = list(adapter.stream_events(process))

    assert len(events) == 1
    assert process.wait(timeout=3) == 3
    result = adapter.collect(prepared)
    assert result.delivery == "confirmed"
    assert result.native_status == "failed"
    assert result.exit_code == 3
    assert "fake agent error" in result.native_error


def stop_process(adapter, process):
    if process.poll() is None:
        process.terminate_group("测试清理", grace_seconds=0.1)


@pytest.mark.plan("A-09-AC1")
def test_timeout_cancel_preserves_partial_workspace_and_kills_group(sandbox):
    adapter = FakeAdapter("timeout")
    prepared = prepare(adapter, sandbox)
    process = adapter.start(prepared)
    events = adapter.stream_events(process)
    try:
        first = next(events)

        cancel = adapter.cancel(process, "测试超时")

        assert json.loads(first.data) == {"message": "fake waiting"}
        assert cancel.signal_sent == "SIGTERM"
        assert not cancel.already_exited
        assert cancel.exit_code == -signal.SIGTERM
        assert list(events) == []
        result = adapter.collect(prepared)
        assert result.delivery == "confirmed"
        assert result.native_status == "interrupted"
        assert (sandbox.repo_dir / "partial.txt").read_text(encoding="utf-8") == "partial\n"
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pgid, 0)
    finally:
        stop_process(adapter, process)


@pytest.mark.plan("A-09-AC1")
def test_sigterm_ignoring_hang_requires_sigkill(sandbox):
    adapter = FakeAdapter(
        {
            "steps": [
                {"op": "emit", "event": {"message": "ready"}},
                {"op": "hang", "ignore_sigterm": True},
            ]
        }
    )
    prepared = prepare(adapter, sandbox)
    process = adapter.start(prepared)
    events = adapter.stream_events(process)
    try:
        assert json.loads(next(events).data) == {"message": "ready"}
        cancel = adapter.cancel(process, "测试强制取消")

        assert cancel.signal_sent == "SIGKILL"
        assert cancel.exit_code == -signal.SIGKILL
        assert adapter.collect(prepared).native_status == "interrupted"
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pgid, 0)
    finally:
        stop_process(adapter, process)


@pytest.mark.plan("A-09-AC1")
def test_start_failure_raises_and_collects_not_sent_failure(sandbox):
    adapter = FakeAdapter("start_failure")
    prepared = prepare(adapter, sandbox)

    with pytest.raises(AgentsCompareError) as error:
        adapter.start(prepared)

    assert error.value.code == "adapter_start_failed"
    result = adapter.collect(prepared)
    assert result.delivery == "not_sent"
    assert result.native_status == "failed"
    assert result.exit_code is None
    assert result.native_error == error.value.details["error"]


@pytest.mark.plan("A-09-AC1")
def test_fake_agent_rechecks_paths_after_prepare(sandbox, tmp_path):
    adapter = FakeAdapter(
        {"steps": [{"op": "write_file", "path": "link/escaped.txt", "content": "x"}]}
    )
    prepared = prepare(adapter, sandbox)
    outside = tmp_path / "outside"
    outside.mkdir()
    (sandbox.repo_dir / "link").symlink_to(outside, target_is_directory=True)

    process = adapter.start(prepared)

    assert process.wait(timeout=3) == 2
    assert not (outside / "escaped.txt").exists()
    assert "越出 repo" in adapter.collect(prepared).native_error


@pytest.mark.plan("A-09-AC1")
def test_delete_file_removes_file_or_symlink_without_touching_target(sandbox):
    (sandbox.repo_dir / "old.txt").write_text("old\n", encoding="utf-8")
    (sandbox.repo_dir / "target.txt").write_text("keep\n", encoding="utf-8")
    link = sandbox.repo_dir / "link.txt"
    link.symlink_to("target.txt")
    adapter = FakeAdapter(
        {
            "steps": [
                {"op": "delete_file", "path": "old.txt"},
                {"op": "delete_file", "path": "link.txt"},
            ]
        }
    )
    prepared = prepare(adapter, sandbox)
    process = adapter.start(prepared)

    assert process.wait(timeout=3) == 0
    assert not (sandbox.repo_dir / "old.txt").exists()
    assert not link.is_symlink()
    assert (sandbox.repo_dir / "target.txt").read_text(encoding="utf-8") == "keep\n"


@pytest.mark.plan("A-09-AC1")
def test_garbage_output_becomes_parse_failure_in_event_recorder(sandbox, db, tmp_path):
    adapter = FakeAdapter("garbage")
    prepared = prepare(adapter, sandbox)
    process = adapter.start(prepared)

    with EventRecorder(db, "run-test", runtime_dir=tmp_path / "runtime") as recorder:
        converted = []
        for event in adapter.stream_events(process):
            converted.extend(recorder.record_raw_line(event.data, received_at=event.received_at))

    assert process.wait(timeout=3) == 0
    assert len(converted) == 1
    assert converted[0]["event_type"] == "event.parse_failed"
    raw_path = tmp_path / "runtime" / "runs" / "run-test" / "raw-events.jsonl"
    assert raw_path.read_bytes() == b"this is not json\n"


@pytest.mark.plan("A-09-AC2")
def test_default_cost_and_account_operations_return_explicit_reasons(sandbox):
    adapter = FakeAdapter("success")
    prepared = prepare(adapter, sandbox)

    cost = adapter.collect_cost(prepared)
    account = adapter.account_snapshot()

    assert cost == Unsupported(
        Capability.supports_cost_report, "fake adapter does not report cost"
    )
    assert account == Unsupported(
        Capability.supports_account_snapshot, "fake adapter has no account"
    )
    assert cost is adapter.capabilities().query(Capability.supports_cost_report)
    assert account is adapter.capabilities().query(Capability.supports_account_snapshot)


@pytest.mark.plan("A-09-AC2")
def test_usage_capability_controls_collection(sandbox):
    usage = {
        "unit": "token",
        "kind": "output_tokens",
        "quantity": "1.25",
        "model": None,
        "source_ref": None,
    }
    supported = FakeAdapter({"steps": [], "usage": [usage]})
    unsupported = FakeAdapter(
        {"steps": [], "usage": [usage]},
        unsupported={Capability.supports_usage_report: "fake usage disabled"},
    )

    supported_result = supported.collect_usage(prepare(supported, sandbox))
    unsupported_result = unsupported.collect_usage(prepare(unsupported, sandbox))

    assert supported_result == UsageRecords(
        (UsageRecord("stream", "token", "output_tokens", "1.25", None, None, "fake-1"),)
    )
    assert unsupported_result == Unsupported(
        Capability.supports_usage_report, "fake usage disabled"
    )
    assert unsupported.capabilities().usage_units == frozenset()
    assert unsupported.capabilities().usage_channels == frozenset()


@pytest.mark.plan("A-09-AC2")
def test_optional_native_cost_report(sandbox):
    adapter = FakeAdapter(
        "success", cost={"amount": "1.25", "currency": "USD", "source": "fake"}
    )

    result = adapter.collect_cost(prepare(adapter, sandbox))

    assert result == AgentCostReport("1.25", "USD", "fake")
    assert adapter.capabilities().is_supported(Capability.supports_cost_report)


@pytest.mark.plan("A-09-AC1")
def test_registry_constructs_fake_with_builtin_scenario():
    adapter = get_adapter("fake", scenario="success")

    assert isinstance(adapter, FakeAdapter)
    assert adapter.name == "fake"
    assert adapter.version == "1"
