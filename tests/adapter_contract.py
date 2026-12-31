import os
import subprocess
import threading
from collections.abc import Callable, Iterator
from dataclasses import fields, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from agentscompare.adapters.spi import (
    USAGE_CHANNELS,
    USAGE_UNITS,
    AccountSnapshot,
    AgentAdapter,
    AgentCostReport,
    AgentProcess,
    AgentProfile,
    CancelResult,
    CandidateResult,
    Capability,
    ExecutionPolicy,
    PreparedRun,
    RawEvent,
    RunSpec,
    Supported,
    Unsupported,
    UsageRecord,
    UsageRecords,
    find_quality_fields,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.events import EventRecorder, get_converter
from agentscompare.sandbox import Sandbox, create_sandbox
from agentscompare.store import connect, migrate

GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
RUN_ID = "adapter-contract-run"

EXPECTED_OUTPUT_FIELDS = {
    CandidateResult: {
        "run_id",
        "delivery",
        "native_status",
        "agent_session_id",
        "exit_code",
        "native_error",
        "workspace_dir",
        "patch_ref",
        "started_at",
        "ended_at",
        "wall_clock_ms",
        "startup_ms",
    },
    CancelResult: {"reason", "requested_at", "signal_sent", "already_exited", "exit_code"},
    UsageRecords: {"records"},
    UsageRecord: {
        "channel",
        "unit",
        "kind",
        "quantity",
        "model",
        "source_ref",
        "parser_version",
    },
    AgentCostReport: {"amount", "currency", "source"},
    AccountSnapshot: {"captured_at", "data"},
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def run_spec() -> RunSpec:
    return RunSpec(
        run_id=RUN_ID,
        task_id="adapter-contract-task",
        task_version=1,
        prompt="执行 Adapter 契约测试场景",
        requested_model=None,
        mode=None,
        timeout_seconds=3.0,
    )


def seed_run(conn) -> None:
    conn.execute(
        "INSERT INTO project (id, name, repo_path, default_branch, created_at) "
        "VALUES ('contract-project', 'contract', '/tmp/contract', 'main', "
        "'2026-12-31T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO requirement "
        "(id, version, project_id, title, spec_path, spec_hash, acceptance_spec, status, "
        "created_at) VALUES ('contract-requirement', 1, 'contract-project', 'R', 'r.yaml', "
        "'h', '[]', 'draft', '2026-12-31T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO task "
        "(id, version, requirement_id, requirement_version, title, goal, non_goals, "
        "base_commit, depends_on, acceptance_spec, verification_spec, task_class, "
        "size_class, comparison_grade, budget_spec, status, created_at) "
        "VALUES ('adapter-contract-task', 1, 'contract-requirement', 1, 'T', 'g', '[]', "
        "'abc', '[]', '[]', '{}', 'feature', 'S', 0, '{}', 'draft', "
        "'2026-12-31T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO run "
        "(id, task_id, task_version, project_id, base_commit, agent_type, lifecycle_stage, "
        "isolation_level, status, created_at) VALUES (?, 'adapter-contract-task', 1, "
        "'contract-project', 'abc', 'contract', 'implementation', 'L1', 'created', "
        "'2026-12-31T00:00:00Z')",
        (RUN_ID,),
    )


def assert_no_quality_fields(value: Any) -> None:
    assert find_quality_fields(value) == []
    assert find_quality_fields(value.to_dict()) == []


def assert_output_contract(value: Any, output_type: type[Any]) -> None:
    assert type(value) is output_type
    assert {field.name for field in fields(value)} == EXPECTED_OUTPUT_FIELDS[output_type]
    assert_no_quality_fields(value)


def read_file(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


class AdapterContract:
    event_timeout = 5.0
    process_timeout = 5.0

    @pytest.fixture(autouse=True)
    def isolated_git(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for name in GIT_ENV_VARS:
            monkeypatch.delenv(name, raising=False)

    @pytest.fixture
    def source_repo(self, tmp_path):
        path = tmp_path / "workspace" / "projects" / "source"
        result = subprocess.run(
            ["git", "init", "-b", "main", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        git(path, "config", "user.name", "Adapter Contract Tests")
        git(path, "config", "user.email", "tests@example.invalid")
        (path / "tracked.txt").write_text("baseline\n", encoding="utf-8")
        git(path, "add", "tracked.txt")
        git(path, "commit", "-m", "baseline")
        return path

    @pytest.fixture
    def sandbox(self, source_repo, tmp_path) -> Sandbox:
        base = git(source_repo, "rev-parse", "HEAD")
        return create_sandbox(source_repo, base, root=tmp_path / "sandboxes", run_id=RUN_ID)

    @pytest.fixture
    def db(self, tmp_path):
        conn = connect(tmp_path / "contract-state.db")
        migrate(conn)
        seed_run(conn)
        yield conn
        conn.close()

    @pytest.fixture
    def make_adapter(self) -> Callable[[str], AgentAdapter]:
        raise NotImplementedError

    @pytest.fixture
    def expected_edits(self) -> Callable[[str], tuple[str, ...]]:
        return lambda kind: ()

    def prepare(
        self,
        adapter: AgentAdapter,
        sandbox: Sandbox,
        *,
        spec: RunSpec | None = None,
        policy: ExecutionPolicy | None = None,
        profile: AgentProfile | None = None,
    ) -> PreparedRun:
        prepared = adapter.prepare(
            spec or run_spec(),
            sandbox,
            policy or ExecutionPolicy(),
            profile or AgentProfile("contract-clean"),
        )
        assert isinstance(prepared, PreparedRun)
        assert find_quality_fields(prepared) == []
        return prepared

    def assert_unsupported(self, result: Any, declared: Unsupported) -> None:
        assert isinstance(result, Unsupported)
        assert result.capability == declared.capability
        assert result.reason == declared.reason
        assert result.reason.strip()
        assert result is not None
        assert result != 0
        assert result != ()
        assert result != {}
        assert_no_quality_fields(result)

    def check_unsupported_operations(self, adapter: AgentAdapter, sandbox: Sandbox) -> None:
        capabilities = adapter.capabilities()
        prepared = self.prepare(adapter, sandbox)
        for capability in Capability:
            declared = capabilities.query(capability)
            if not isinstance(declared, Unsupported):
                continue

            spec = run_spec()
            policy = ExecutionPolicy()
            profile = AgentProfile("contract-clean")
            result: Any
            if capability == Capability.supports_model_selection:
                spec = replace(spec, requested_model="contract-model")
                result = adapter.prepare(spec, sandbox, policy, profile)
            elif capability == Capability.supports_plan_mode:
                spec = replace(spec, mode="plan")
                result = adapter.prepare(spec, sandbox, policy, profile)
            elif capability == Capability.supports_read_only_mode:
                policy = ExecutionPolicy(read_only=True)
                result = adapter.prepare(spec, sandbox, policy, profile)
            elif capability == Capability.supports_permission_policy:
                policy = ExecutionPolicy(permission_policy={"rule": "value"})
                result = adapter.prepare(spec, sandbox, policy, profile)
            elif capability == Capability.supports_clean_profile:
                profile = AgentProfile("contract-clean", path=sandbox.path / "profile")
                result = adapter.prepare(spec, sandbox, policy, profile)
            elif capability == Capability.supports_usage_report:
                result = adapter.collect_usage(prepared)
            elif capability == Capability.supports_cost_report:
                result = adapter.collect_cost(prepared)
            elif capability == Capability.supports_account_snapshot:
                result = adapter.account_snapshot()
            else:
                continue
            self.assert_unsupported(result, declared)

    def check_supported_operations(self, adapter: AgentAdapter, prepared: PreparedRun) -> None:
        capabilities = adapter.capabilities()
        if capabilities.is_supported(Capability.supports_usage_report):
            usage = adapter.collect_usage(prepared)
            assert_output_contract(usage, UsageRecords)
            for record in usage.records:
                assert_output_contract(record, UsageRecord)
                assert record.channel in capabilities.usage_channels
                assert record.unit in capabilities.usage_units
        if capabilities.is_supported(Capability.supports_cost_report):
            cost = adapter.collect_cost(prepared)
            assert_output_contract(cost, AgentCostReport)
        if capabilities.is_supported(Capability.supports_account_snapshot):
            snapshot = adapter.account_snapshot()
            assert_output_contract(snapshot, AccountSnapshot)

    def iter_events(
        self, adapter: AgentAdapter, process: AgentProcess, timeout: float | None = None
    ) -> Iterator[RawEvent]:
        timeout = self.event_timeout if timeout is None else timeout
        timed_out = threading.Event()
        watchdog_errors: list[Exception] = []

        def stop_process_group() -> None:
            timed_out.set()
            try:
                process.terminate_group("契约测试事件读取超时", grace_seconds=0.1)
            except Exception as exc:
                watchdog_errors.append(exc)

        watchdog = threading.Timer(timeout, stop_process_group)
        watchdog.daemon = True
        watchdog.start()
        try:
            for event in adapter.stream_events(process):
                assert not timed_out.is_set(), "Adapter 事件读取超时"
                assert isinstance(event, RawEvent)
                yield event
        finally:
            watchdog.cancel()
        assert not watchdog_errors, watchdog_errors
        assert not timed_out.is_set(), "Adapter 事件读取超时"

    def cleanup_process(self, adapter: AgentAdapter, process: AgentProcess) -> None:
        if process.poll() is None:
            adapter.cancel(process, "契约测试清理")
        else:
            process.wait(timeout=1)

    @pytest.mark.plan("A-09-AC1")
    def test_capabilities_are_complete_valid_and_stable(self, make_adapter):
        adapter = make_adapter("success_with_edit")

        first = adapter.capabilities()
        second = adapter.capabilities()

        assert first == second
        assert set(first.features) == set(Capability)
        assert len(first.features) == 11
        assert first.usage_units <= USAGE_UNITS
        assert first.usage_channels <= USAGE_CHANNELS
        for capability in Capability:
            status = first.query(capability)
            assert status.capability == capability
            assert isinstance(status, Supported | Unsupported)
            if isinstance(status, Unsupported):
                assert status.reason.strip()
            assert_no_quality_fields(status)
        assert_no_quality_fields(first)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC2")
    def test_unsupported_operations_return_the_declared_reason(self, make_adapter, sandbox):
        self.check_unsupported_operations(make_adapter("success_with_edit"), sandbox)

    @pytest.mark.plan("A-09-AC1")
    def test_prepare_only_creates_control_directory(self, make_adapter, sandbox, monkeypatch):
        adapter = make_adapter("success_with_edit")
        before = git(sandbox.repo_dir, "status", "--porcelain")

        def fail_popen(*args, **kwargs):
            raise AssertionError("prepare 不得启动进程")

        with monkeypatch.context() as patch:
            for name in GIT_ENV_VARS:
                patch.setenv(name, f"contract-sentinel-{name}")
            patch.setattr(subprocess, "Popen", fail_popen)
            prepared = self.prepare(adapter, sandbox)

        assert git(sandbox.repo_dir, "status", "--porcelain") == before
        assert prepared.cwd == sandbox.repo_dir
        assert prepared.env["TMPDIR"] == str(sandbox.tmp_dir)
        assert all(name not in prepared.env for name in GIT_ENV_VARS)
        assert prepared.control_dir == sandbox.path / "adapter"
        assert sandbox.repo_dir not in prepared.control_dir.parents
        assert prepared.control_dir.stat().st_mode & 0o777 == 0o700
        assert get_converter(prepared.converter_name) is not None
        assert not (prepared.control_dir / "process.json").exists()
        assert not (prepared.control_dir / "exit.json").exists()

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC3")
    def test_success_streams_recordable_events_and_collects_completed_result(
        self, make_adapter, expected_edits, sandbox, db, tmp_path
    ):
        adapter = make_adapter("success_with_edit")
        prepared = self.prepare(adapter, sandbox)
        edited_paths = expected_edits("success_with_edit")
        before = {path: read_file(sandbox.repo_dir / path) for path in edited_paths}
        process = adapter.start(prepared)
        try:
            events = []
            with EventRecorder(db, RUN_ID, runtime_dir=tmp_path / "event-runtime") as recorder:
                for event in self.iter_events(adapter, process):
                    assert isinstance(event, RawEvent)
                    assert_no_quality_fields(event)
                    recorder.record_raw_line(event.data, received_at=event.received_at)
                    events.append(event)
            assert process.wait(timeout=self.process_timeout) == 0

            assert events
            result = adapter.collect(prepared)
            assert result.run_id == RUN_ID
            assert result.delivery == "confirmed"
            assert result.native_status == "completed"
            assert result.exit_code == 0
            assert result.patch_ref is None
            assert result.started_at is not None
            assert result.ended_at is not None
            assert datetime.fromisoformat(result.started_at) <= datetime.fromisoformat(
                result.ended_at
            )
            assert isinstance(result.wall_clock_ms, int) and result.wall_clock_ms >= 0
            assert isinstance(result.startup_ms, int) and result.startup_ms >= 0
            for path, original in before.items():
                assert read_file(sandbox.repo_dir / path) != original
            assert_output_contract(result, CandidateResult)
            self.check_supported_operations(adapter, prepared)
        finally:
            self.cleanup_process(adapter, process)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC3")
    def test_agent_error_collects_failed_result(self, make_adapter, sandbox):
        adapter = make_adapter("agent_error")
        prepared = self.prepare(adapter, sandbox)
        process = adapter.start(prepared)
        try:
            for event in self.iter_events(adapter, process):
                assert_no_quality_fields(event)
            exit_code = process.wait(timeout=self.process_timeout)

            assert exit_code is not None and exit_code != 0
            result = adapter.collect(prepared)
            assert result.delivery == "confirmed"
            assert result.native_status == "failed"
            assert result.exit_code == exit_code
            assert_output_contract(result, CandidateResult)
        finally:
            self.cleanup_process(adapter, process)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC3")
    def test_hang_cancel_preserves_edits_and_clears_process_group(
        self, make_adapter, expected_edits, sandbox
    ):
        adapter = make_adapter("hang")
        prepared = self.prepare(adapter, sandbox)
        process = adapter.start(prepared)
        try:
            first_event = None
            for event in self.iter_events(adapter, process):
                first_event = event
                break
            assert isinstance(first_event, RawEvent)
            assert_no_quality_fields(first_event)

            cancelled = adapter.cancel(process, "契约测试取消")

            assert_output_contract(cancelled, CancelResult)
            result = adapter.collect(prepared)
            assert result.delivery == "confirmed"
            assert result.native_status == "interrupted"
            assert_output_contract(result, CandidateResult)
            for path in expected_edits("hang"):
                assert (sandbox.repo_dir / path).is_file()
            with pytest.raises(ProcessLookupError):
                os.killpg(process.pgid, 0)
        finally:
            self.cleanup_process(adapter, process)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC3")
    def test_start_failure_raises_stable_error_and_collects_not_sent(
        self, make_adapter, sandbox
    ):
        adapter = make_adapter("start_failure")
        prepared = self.prepare(adapter, sandbox)

        with pytest.raises(AgentsCompareError) as error:
            adapter.start(prepared)

        assert error.value.code == "adapter_start_failed"
        result = adapter.collect(prepared)
        assert result.delivery == "not_sent"
        assert result.native_status == "failed"
        assert_output_contract(result, CandidateResult)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC3")
    def test_collect_without_exit_metadata_reports_unknown(self, make_adapter, sandbox):
        adapter = make_adapter("success_with_edit")
        prepared = self.prepare(adapter, sandbox)
        process = adapter.start(prepared)
        try:
            for event in self.iter_events(adapter, process):
                assert_no_quality_fields(event)
            assert process.wait(timeout=self.process_timeout) == 0
            (prepared.control_dir / "exit.json").unlink()

            result = adapter.collect(prepared)

            assert result.delivery == "confirmed"
            assert result.native_status == "unknown"
            assert_output_contract(result, CandidateResult)
        finally:
            self.cleanup_process(adapter, process)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC3")
    def test_output_fields_are_frozen_and_serialization_has_no_quality_judgment(self, tmp_path):
        for output_type, expected in EXPECTED_OUTPUT_FIELDS.items():
            assert {field.name for field in fields(output_type)} == expected

        usage = UsageRecord("stream", "token", "input_tokens", 1, None, None, "contract-1")
        samples = (
            usage,
            CandidateResult(
                run_id=RUN_ID,
                delivery="confirmed",
                native_status="completed",
                agent_session_id=None,
                exit_code=0,
                native_error=None,
                workspace_dir=tmp_path / "repo",
                patch_ref=None,
                started_at="2026-12-31T00:00:00.000+00:00",
                ended_at="2026-12-31T00:00:01.000+00:00",
                wall_clock_ms=1000,
                startup_ms=1,
            ),
            CancelResult("取消", "2026-12-31T00:00:00.000+00:00", "SIGTERM", False, -15),
            UsageRecords((usage,)),
            AgentCostReport("1.25", "USD", "contract"),
            AccountSnapshot("2026-12-31T00:00:00.000+00:00", {"plan": "contract"}),
        )
        for sample in samples:
            assert_output_contract(sample, type(sample))
