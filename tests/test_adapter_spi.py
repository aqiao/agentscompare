import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

import agentscompare.adapters.process as process_module
import agentscompare.adapters.spi as spi_module
from agentscompare.adapters import (
    ADAPTER_SPI_VERSION,
    AccountSnapshot,
    AgentCapabilities,
    AgentCostReport,
    AgentProfile,
    CancelResult,
    CandidateResult,
    Capability,
    ExecutionPolicy,
    PreparedRun,
    RawEvent,
    RunSpec,
    SubprocessAgentProcess,
    Supported,
    Unsupported,
    UsageRecord,
    UsageRecords,
    collect_from_control_dir,
    find_quality_fields,
    get_adapter,
    register_adapter,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.sandbox import Sandbox, sandbox_env

EXPECTED_CAPABILITIES = [
    "supports_headless",
    "supports_stream_events",
    "supports_model_selection",
    "supports_plan_mode",
    "supports_session_resume",
    "supports_usage_report",
    "supports_cost_report",
    "supports_account_snapshot",
    "supports_read_only_mode",
    "supports_permission_policy",
    "supports_clean_profile",
]
STARTED_AT = "2026-01-02T03:04:05.000+00:00"
ENDED_AT = "2026-01-02T03:04:06.234+00:00"


def all_supported() -> AgentCapabilities:
    return AgentCapabilities(
        features={capability: Supported(capability) for capability in Capability},
        usage_units=frozenset({"token"}),
        usage_channels=frozenset({"stream"}),
    )


def make_prepared(tmp_path: Path, argv: tuple[str, ...] = ("unused",)) -> PreparedRun:
    sandbox_path = tmp_path / "sandbox"
    repo_dir = sandbox_path / "repo"
    tmp_dir = sandbox_path / "tmp"
    control_dir = sandbox_path / "adapter"
    repo_dir.mkdir(parents=True)
    tmp_dir.mkdir()
    control_dir.mkdir(mode=0o700)
    sandbox = Sandbox(
        id="a" * 32,
        path=sandbox_path,
        repo_dir=repo_dir,
        tmp_dir=tmp_dir,
        base_commit="0" * 40,
        branch="main",
        run_id="run-test",
        project_id=None,
        created_at=STARTED_AT,
    )
    return PreparedRun(
        run_spec=RunSpec(
            run_id="run-test",
            task_id="task-test",
            task_version=1,
            prompt="测试提示词",
            requested_model=None,
            mode=None,
            timeout_seconds=None,
        ),
        adapter_name="test",
        adapter_version="1",
        sandbox=sandbox,
        argv=argv,
        env=sandbox_env(sandbox, {}),
        cwd=repo_dir,
        control_dir=control_dir,
        converter_name="generic-jsonl",
        state={},
    )


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def process_data() -> dict:
    return {
        "pid": 1234,
        "pgid": 1234,
        "argv": ["agent", "prompt"],
        "started_at": STARTED_AT,
        "startup_ms": 12,
    }


def exit_data(**overrides) -> dict:
    data = {
        "exit_code": 0,
        "signal": None,
        "ended_at": ENDED_AT,
        "cancelled": False,
        "cancel_reason": None,
        "start_failed": False,
        "start_error": None,
    }
    data.update(overrides)
    return data


def assert_utc_milliseconds(value: str) -> None:
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo == UTC
    assert parsed.microsecond % 1000 == 0


def test_spi_version_and_eleven_capabilities_match_architecture():
    assert ADAPTER_SPI_VERSION == "1"
    assert [capability.value for capability in Capability] == EXPECTED_CAPABILITIES
    assert len(Capability) == 11


def test_capabilities_query_and_serialization():
    capabilities = all_supported()

    assert capabilities.query(Capability.supports_headless) == Supported(
        Capability.supports_headless
    )
    assert capabilities.is_supported(Capability.supports_headless)
    assert capabilities.to_dict() == {
        "features": {
            capability.value: {"status": "supported"} for capability in Capability
        },
        "usage_units": ["token"],
        "usage_channels": ["stream"],
    }


def test_missing_capability_has_stable_error_and_details():
    features = {capability: Supported(capability) for capability in Capability}
    del features[Capability.supports_plan_mode]

    with pytest.raises(AgentsCompareError) as error:
        AgentCapabilities(features, frozenset({"token"}), frozenset({"stream"}))

    assert error.value.code == "adapter_capability_undeclared"
    assert error.value.details == {"missing": ["supports_plan_mode"]}


def test_capability_key_and_value_must_match():
    features = {capability: Supported(capability) for capability in Capability}
    features[Capability.supports_plan_mode] = Supported(Capability.supports_headless)

    with pytest.raises(AgentsCompareError) as error:
        AgentCapabilities(features, frozenset({"token"}), frozenset({"stream"}))

    assert error.value.code == "adapter_capability_invalid"


@pytest.mark.parametrize(
    ("units", "channels"),
    [
        (frozenset({"unknown"}), frozenset({"stream"})),
        (frozenset({"token"}), frozenset({"unknown"})),
    ],
)
def test_usage_units_and_channels_must_be_known(units, channels):
    with pytest.raises(AgentsCompareError) as error:
        AgentCapabilities(all_supported().features, units, channels)

    assert error.value.code == "adapter_capability_invalid"


@pytest.mark.parametrize(
    ("units", "channels"),
    [(frozenset(), frozenset({"stream"})), (frozenset({"token"}), frozenset())],
)
def test_supported_usage_requires_units_and_channels(units, channels):
    with pytest.raises(AgentsCompareError) as error:
        AgentCapabilities(all_supported().features, units, channels)

    assert error.value.code == "adapter_capability_invalid"


@pytest.mark.parametrize(
    ("units", "channels"),
    [(frozenset({"token"}), frozenset()), (frozenset(), frozenset({"stream"}))],
)
def test_unsupported_usage_forbids_units_and_channels(units, channels):
    features = dict(all_supported().features)
    features[Capability.supports_usage_report] = Unsupported(
        Capability.supports_usage_report, "没有用量数据"
    )

    with pytest.raises(AgentsCompareError) as error:
        AgentCapabilities(features, units, channels)

    assert error.value.code == "adapter_capability_invalid"


@pytest.mark.parametrize("reason", ["", " ", "\n\t"])
def test_unsupported_requires_nonblank_reason(reason):
    with pytest.raises(AgentsCompareError) as error:
        Unsupported(Capability.supports_cost_report, reason)

    assert error.value.code == "adapter_unsupported_reason_required"


@pytest.mark.plan("A-09-AC2")
def test_unsupported_capability_returns_explicit_reason():
    features = dict(all_supported().features)
    features[Capability.supports_cost_report] = Unsupported(
        Capability.supports_cost_report, "fake adapter does not report cost"
    )
    capabilities = AgentCapabilities(features, frozenset({"token"}), frozenset({"stream"}))

    result = capabilities.query(Capability.supports_cost_report)

    assert isinstance(result, Unsupported)
    assert result.reason == "fake adapter does not report cost"
    assert result.status == "unsupported"
    assert result.to_dict() == {
        "status": "unsupported",
        "reason": "fake adapter does not report cost",
    }
    assert result is not None
    assert not capabilities.is_supported(Capability.supports_cost_report)


def test_find_quality_fields_recurses_dataclasses_mappings_and_sequences():
    @dataclass(frozen=True)
    class Details:
        score: int
        label: str

    @dataclass(frozen=True)
    class State:
        details: Details

    value = {
        "state": State(Details(score=9, label="raw")),
        "items": [{"evaluation_status": "unknown"}, ("safe", {"passed": True})],
    }

    assert find_quality_fields(value) == [
        "state.details.score",
        "items[0].evaluation_status",
        "items[1][1].passed",
    ]


@pytest.mark.plan("A-09-AC3")
def test_candidate_result_has_no_quality_fields(tmp_path):
    result = CandidateResult(
        run_id="run-test",
        delivery="confirmed",
        native_status="completed",
        agent_session_id="session-test",
        exit_code=0,
        native_error=None,
        workspace_dir=tmp_path / "repo",
        patch_ref=None,
        started_at=STARTED_AT,
        ended_at=ENDED_AT,
        wall_clock_ms=1234,
        startup_ms=12,
    )

    assert find_quality_fields(result) == []
    assert find_quality_fields(result.to_dict()) == []
    assert result.to_dict()["workspace_dir"] == str(tmp_path / "repo")


def test_output_dataclasses_serialize_without_bytes():
    raw = RawEvent(b'{"event": 1}\n', STARTED_AT)
    cancel = CancelResult("测试取消", STARTED_AT, "SIGTERM", False, -15)
    usage = UsageRecord("stream", "token", "input_tokens", 12, "model", "ref", "1")
    records = UsageRecords((usage,))
    cost = AgentCostReport("1.25", "USD", "native")
    account = AccountSnapshot(STARTED_AT, {"plan": "test"})

    assert raw.to_dict() == {"received_at": STARTED_AT}
    assert cancel.to_dict()["signal_sent"] == "SIGTERM"
    assert records.to_dict() == {"records": [usage.to_dict()]}
    assert cost.to_dict() == {"amount": "1.25", "currency": "USD", "source": "native"}
    assert account.to_dict() == {"captured_at": STARTED_AT, "data": {"plan": "test"}}


def test_adapter_registry_registers_and_passes_options():
    class StubAdapter:
        def __init__(self, **options):
            self.options = options

    register_adapter("test-stub", StubAdapter)

    adapter = get_adapter("test-stub", option="value")

    assert isinstance(adapter, StubAdapter)
    assert adapter.options == {"option": "value"}
    with pytest.raises(AgentsCompareError) as error:
        register_adapter("test-stub", StubAdapter)
    assert error.value.code == "adapter_already_registered"


def test_adapter_registry_rejects_unknown_name():
    with pytest.raises(AgentsCompareError) as error:
        get_adapter("does-not-exist")

    assert error.value.code == "unknown_adapter"
    assert error.value.details == {"agent_type": "does-not-exist"}


def test_lazy_adapter_import_failure_preserves_registration(monkeypatch):
    monkeypatch.delitem(spi_module._adapter_factories, "fake", raising=False)

    def fail_import(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(spi_module.importlib, "import_module", fail_import)

    for _ in range(2):
        with pytest.raises(ModuleNotFoundError, match="agentscompare.adapters.fake"):
            get_adapter("fake")
    with pytest.raises(AgentsCompareError) as error:
        register_adapter("fake", lambda: None)
    assert error.value.code == "adapter_already_registered"


def test_subprocess_writes_control_files_and_reads_lines(tmp_path):
    script = (
        "import sys; sys.stdout.buffer.write(b'first\\nsecond\\n'); "
        "sys.stderr.write('warning\\n')"
    )
    prepared = make_prepared(tmp_path, (sys.executable, "-c", script))

    process = SubprocessAgentProcess.spawn(prepared)

    process_json = read_json(prepared.control_dir / "process.json")
    assert process_json["pid"] == process.pid
    assert process_json["pgid"] == process.pgid == os.getpgid(process.pid)
    assert process.pgid == process.pid
    assert process_json["argv"] == list(prepared.argv)
    assert process_json["started_at"] == process.started_at
    assert isinstance(process_json["startup_ms"], int)
    assert process.started_at == process_json["started_at"]
    assert process.prepared == prepared
    assert_utc_milliseconds(process.started_at)
    assert list(process.iter_stdout_lines()) == [b"first", b"second"]
    assert process.wait(timeout=5) == 0
    exit_json = read_json(prepared.control_dir / "exit.json")
    assert exit_json["exit_code"] == 0
    assert exit_json["signal"] is None
    assert not exit_json["cancelled"]
    assert not exit_json["start_failed"]
    assert exit_json["cancel_reason"] is None
    assert exit_json["start_error"] is None
    assert_utc_milliseconds(exit_json["ended_at"])
    for name in ("process.json", "exit.json", "stderr.log"):
        assert stat.S_IMODE((prepared.control_dir / name).stat().st_mode) == 0o600
    assert (prepared.control_dir / "stderr.log").read_text(encoding="utf-8") == "warning\n"


def test_subprocess_metadata_failure_kills_spawned_process(monkeypatch, tmp_path):
    prepared = make_prepared(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)"))
    created = []
    real_popen = process_module.subprocess.Popen

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        created.append(process)
        return process

    def fail_write(*args, **kwargs):
        raise OSError("磁盘已满")

    monkeypatch.setattr(process_module.subprocess, "Popen", capture_popen)
    monkeypatch.setattr(process_module, "_write_control_json", fail_write)

    with pytest.raises(OSError, match="磁盘已满"):
        SubprocessAgentProcess.spawn(prepared)

    process = created[0]
    assert process.returncode == -signal.SIGKILL
    assert process.stdout is not None
    assert process.stdout.closed
    with pytest.raises(ProcessLookupError):
        os.killpg(process.pid, 0)


def test_subprocess_wait_timeout_does_not_write_exit(tmp_path):
    prepared = make_prepared(tmp_path, (sys.executable, "-c", "import time; time.sleep(0.1)"))
    process = SubprocessAgentProcess.spawn(prepared)

    assert process.wait(timeout=0.001) is None
    assert not (prepared.control_dir / "exit.json").exists()
    assert process.wait(timeout=5) == 0
    assert read_json(prepared.control_dir / "exit.json")["exit_code"] == 0


def test_subprocess_start_failure_writes_exit_and_raises(tmp_path):
    executable = tmp_path / "missing-agent"
    prepared = make_prepared(tmp_path, (str(executable), "argument"))

    with pytest.raises(AgentsCompareError) as error:
        SubprocessAgentProcess.spawn(prepared)

    assert error.value.code == "adapter_start_failed"
    assert error.value.details["argv"] == [str(executable), "argument"]
    assert error.value.details["error"]
    result = read_json(prepared.control_dir / "exit.json")
    assert result["start_failed"]
    assert result["exit_code"] is None
    assert result["signal"] is None
    assert not result["cancelled"]
    assert result["start_error"] == error.value.details["error"]
    assert not (prepared.control_dir / "process.json").exists()
    assert stat.S_IMODE((prepared.control_dir / "exit.json").stat().st_mode) == 0o600


def live_group_processes(pgid: int) -> list[str]:
    result = subprocess.run(
        ["ps", "-eo", "pgid=,stat=,args="],
        capture_output=True,
        text=True,
        check=True,
    )
    return [
        line
        for line in result.stdout.splitlines()
        if line.split(None, 2)[0] == str(pgid) and not line.split(None, 2)[1].startswith("Z")
    ]


def test_terminate_group_kills_sigterm_ignoring_process_tree(tmp_path):
    script = textwrap.dedent(
        """
        import signal
        import subprocess
        import sys
        import time

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = subprocess.Popen([
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        ])
        print(child.pid, flush=True)
        while True:
            time.sleep(1)
        """
    )
    prepared = make_prepared(tmp_path, (sys.executable, "-c", script))
    process = SubprocessAgentProcess.spawn(prepared)
    lines = process.iter_stdout_lines()
    child_pid = int(next(lines))

    try:
        result = process.terminate_group("测试超时", grace_seconds=0.1)

        assert result.reason == "测试超时"
        assert result.signal_sent == "SIGKILL"
        assert not result.already_exited
        assert result.exit_code == -signal.SIGKILL
        assert_utc_milliseconds(result.requested_at)
        assert list(lines) == []
        exit_json = read_json(prepared.control_dir / "exit.json")
        assert exit_json["cancelled"]
        assert exit_json["cancel_reason"] == "测试超时"
        assert exit_json["signal"] == signal.SIGKILL
        assert exit_json["exit_code"] is None
        deadline = time.monotonic() + 2
        while live_group_processes(process.pgid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert live_group_processes(process.pgid) == []
        assert process.wait(timeout=0) == -signal.SIGKILL
        assert read_json(prepared.control_dir / "exit.json") == exit_json
    finally:
        try:
            os.killpg(process.pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=1)
        try:
            os.kill(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_terminate_group_cleans_children_after_group_leader_exits(tmp_path):
    script = textwrap.dedent(
        """
        import subprocess
        import sys

        subprocess.Popen([
            sys.executable,
            "-c",
            "import os, signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print(os.getpid(), flush=True); "
            "time.sleep(60)",
        ])
        """
    )
    prepared = make_prepared(tmp_path, (sys.executable, "-c", script))
    process = SubprocessAgentProcess.spawn(prepared)
    lines = process.iter_stdout_lines()
    child_pid = int(next(lines))
    assert process.wait(timeout=5) == 0

    try:
        result = process.terminate_group("清理残留进程", grace_seconds=0.1)

        assert result.signal_sent == "SIGKILL"
        assert result.already_exited
        assert result.exit_code == 0
        assert list(lines) == []
        exit_json = read_json(prepared.control_dir / "exit.json")
        assert not exit_json["cancelled"]
        assert exit_json["cancel_reason"] is None
        assert exit_json["exit_code"] == 0
        assert exit_json["signal"] is None
        deadline = time.monotonic() + 2
        while live_group_processes(process.pgid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert live_group_processes(process.pgid) == []
        assert collect_from_control_dir(prepared).native_status == "completed"
    finally:
        try:
            os.killpg(process.pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            os.kill(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.mark.parametrize(
    ("process_json", "exit_json", "delivery", "native_status"),
    [
        (None, None, "unknown", "unknown"),
        (process_data(), None, "confirmed", "unknown"),
        (process_data(), exit_data(), "confirmed", "completed"),
        (process_data(), exit_data(exit_code=3), "confirmed", "failed"),
        (
            process_data(),
            exit_data(exit_code=None, signal=15, cancelled=True, cancel_reason="取消"),
            "confirmed",
            "interrupted",
        ),
        (
            process_data(),
            exit_data(exit_code=None, signal=9),
            "confirmed",
            "interrupted",
        ),
        (
            process_data(),
            exit_data(exit_code=7, cancelled=True, cancel_reason="取消"),
            "confirmed",
            "interrupted",
        ),
        (
            None,
            exit_data(exit_code=None, start_failed=True, start_error="启动失败"),
            "not_sent",
            "failed",
        ),
        (
            process_data(),
            exit_data(exit_code=None, start_failed=True, start_error="启动失败"),
            "not_sent",
            "failed",
        ),
        (process_data(), exit_data(exit_code=None), "confirmed", "unknown"),
    ],
)
def test_collect_from_control_dir_maps_process_and_exit_states(
    tmp_path, process_json, exit_json, delivery, native_status
):
    prepared = make_prepared(tmp_path)
    if process_json is not None:
        write_json(prepared.control_dir / "process.json", process_json)
    if exit_json is not None:
        write_json(prepared.control_dir / "exit.json", exit_json)

    result = collect_from_control_dir(prepared, session_id="session-test")

    assert result.run_id == "run-test"
    assert result.delivery == delivery
    assert result.native_status == native_status
    assert result.agent_session_id == "session-test"
    assert result.workspace_dir == prepared.sandbox.repo_dir
    assert result.patch_ref is None
    assert result.started_at == (STARTED_AT if process_json is not None else None)
    assert result.ended_at == (ENDED_AT if exit_json is not None else None)
    assert result.startup_ms == (12 if process_json is not None else None)
    expected_wall_clock = 1234 if process_json is not None and exit_json is not None else None
    assert result.wall_clock_ms == expected_wall_clock
    assert result.exit_code == (exit_json["exit_code"] if exit_json is not None else None)


@pytest.mark.parametrize("content", ["{", "[]"])
def test_collect_rejects_invalid_control_json(tmp_path, content):
    prepared = make_prepared(tmp_path)
    path = prepared.control_dir / "process.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(AgentsCompareError) as error:
        collect_from_control_dir(prepared)

    assert error.value.code == "adapter_control_file_invalid"
    assert error.value.details == {"path": str(path)}


def test_collect_uses_start_error_or_stderr_tail(tmp_path):
    failed_start = make_prepared(tmp_path / "start")
    write_json(
        failed_start.control_dir / "exit.json",
        exit_data(exit_code=None, start_failed=True, start_error="原始启动错误"),
    )
    (failed_start.control_dir / "stderr.log").write_text("其他错误", encoding="utf-8")
    assert collect_from_control_dir(failed_start).native_error == "原始启动错误"

    completed = make_prepared(tmp_path / "stderr")
    write_json(completed.control_dir / "process.json", process_data())
    write_json(completed.control_dir / "exit.json", exit_data(exit_code=3))
    stderr = "x" * 20000 + "界" * 4001
    (completed.control_dir / "stderr.log").write_text(stderr, encoding="utf-8")
    result = collect_from_control_dir(completed)
    assert result.native_error == stderr[-4000:]
    assert result.native_status == "failed"


def test_prepared_run_keeps_frozen_execution_inputs(tmp_path):
    prepared = make_prepared(tmp_path)

    assert prepared.env["TMPDIR"] == str(prepared.sandbox.tmp_dir)
    assert prepared.cwd == prepared.sandbox.repo_dir
    assert prepared.control_dir == prepared.sandbox.path / "adapter"
    assert ExecutionPolicy() == ExecutionPolicy(False, (), None)
    assert AgentProfile("clean").path is None
