"""Kimi Code 非交互 Adapter 与 Run 配置构造。"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from agentscompare.adapters.kimi_profile import (
    build_kimi_invocation,
    effective_config_hash,
    load_kimi_profile,
)
from agentscompare.adapters.kimi_usage import (
    collect_kimi_usage,
    find_kimi_usage_source_files,
)
from agentscompare.adapters.process import (
    SubprocessAgentProcess,
    _read_control_json,
    collect_from_control_dir,
)
from agentscompare.adapters.spi import (
    AccountSnapshot,
    AgentCapabilities,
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
    UsageRecords,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.runs import RunConfig
from agentscompare.sandbox import Sandbox, sandbox_env


def detect_kimi_version(
    executable: Sequence[str] = ("kimi",), env: Mapping[str, str] | None = None
) -> str:
    argv = [*executable, "--version"]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            env=None if env is None else dict(env),
        )
    except OSError as exc:
        raise AgentsCompareError(
            "kimi_version_unavailable",
            f"无法执行 Kimi 版本命令：{exc}",
            {"argv": argv, "error": str(exc)},
        ) from exc
    version = completed.stdout.strip()
    if completed.returncode != 0 or not version:
        raise AgentsCompareError(
            "kimi_version_unavailable",
            "Kimi 版本命令失败或未返回版本",
            {
                "argv": argv,
                "exit_code": completed.returncode,
                "stderr": completed.stderr[-4000:],
            },
        )
    return version


def _stdout_summary(path: Path) -> tuple[bool, bool, str | None]:
    has_agent_output = False
    has_resume_hint = False
    session_id = None
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return has_agent_output, has_resume_hint, session_id
    with stream:
        for raw_line in stream:
            try:
                value = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(value, dict):
                continue
            if value.get("role") in {"assistant", "tool"}:
                has_agent_output = True
            if value.get("role") == "meta" and value.get("type") == "session.resume_hint":
                has_resume_hint = True
                if isinstance(value.get("session_id"), str):
                    session_id = value["session_id"]
    return has_agent_output, has_resume_hint, session_id


def _stderr_tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 4000))
            return stream.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


class KimiAdapter:
    name = "kimi"
    version = "1"

    def __init__(
        self,
        *,
        kimi_version: str,
        default_model: str | None = None,
        profile_root: Path | None = None,
        executable: Sequence[str] = ("kimi",),
        credentials_source: Path | None = None,
        cancel_grace_seconds: float = 5.0,
    ) -> None:
        self.kimi_version = kimi_version
        self.default_model = default_model
        self.profile_root = profile_root
        self.executable = tuple(executable)
        self.credentials_source = credentials_source
        self.cancel_grace_seconds = cancel_grace_seconds
        self._capabilities = AgentCapabilities(
            features={
                Capability.supports_headless: Supported(Capability.supports_headless),
                Capability.supports_stream_events: Supported(
                    Capability.supports_stream_events
                ),
                Capability.supports_model_selection: Supported(
                    Capability.supports_model_selection
                ),
                Capability.supports_plan_mode: Unsupported(
                    Capability.supports_plan_mode, "Kimi -p conflicts with --plan"
                ),
                Capability.supports_session_resume: Unsupported(
                    Capability.supports_session_resume, "Each Run creates a new Kimi session"
                ),
                Capability.supports_usage_report: Supported(Capability.supports_usage_report),
                Capability.supports_cost_report: Unsupported(
                    Capability.supports_cost_report, "Kimi adapter does not report cost"
                ),
                Capability.supports_account_snapshot: Unsupported(
                    Capability.supports_account_snapshot,
                    "Kimi adapter has no account snapshot interface",
                ),
                Capability.supports_read_only_mode: Unsupported(
                    Capability.supports_read_only_mode,
                    "Kimi adapter does not provide a read-only mode",
                ),
                Capability.supports_permission_policy: Unsupported(
                    Capability.supports_permission_policy,
                    "Permissions are provided only by the controlled profile",
                ),
                Capability.supports_clean_profile: Supported(
                    Capability.supports_clean_profile
                ),
            },
            usage_units=frozenset({"token"}),
            usage_channels=frozenset({"session_file"}),
        )

    def capabilities(self) -> AgentCapabilities:
        return self._capabilities

    def prepare(
        self,
        run_spec: RunSpec,
        sandbox: Sandbox,
        policy: ExecutionPolicy,
        profile: AgentProfile,
    ) -> PreparedRun | Unsupported:
        requirements = (
            (run_spec.mode == "plan", Capability.supports_plan_mode),
            (policy.read_only, Capability.supports_read_only_mode),
            (bool(policy.permission_policy), Capability.supports_permission_policy),
        )
        for required, capability in requirements:
            status = self._capabilities.query(capability)
            if required and isinstance(status, Unsupported):
                return status

        model = run_spec.requested_model or self.default_model
        if model is None or not model.strip():
            raise AgentsCompareError(
                "kimi_model_required",
                "Kimi Run 必须通过 requested_model 或 default_model 指定模型",
                {"requested_model": run_spec.requested_model},
            )
        controlled_profile = load_kimi_profile(profile.path or self.profile_root)
        control_dir = sandbox.path / "adapter"
        control_dir.mkdir(mode=0o700, exist_ok=True)
        control_dir.chmod(0o700)
        invocation = build_kimi_invocation(
            controlled_profile,
            model=model,
            prompt=run_spec.prompt,
            kimi_home=control_dir / "kimi-home",
            kimi_version=self.kimi_version,
            base_env=sandbox_env(sandbox),
            credentials_source=self.credentials_source,
        )
        return PreparedRun(
            run_spec=run_spec,
            adapter_name=self.name,
            adapter_version=self.version,
            sandbox=sandbox,
            argv=(*self.executable, *invocation.argv[1:]),
            env=invocation.env,
            cwd=sandbox.repo_dir,
            control_dir=control_dir,
            converter_name="kimi-stream-json",
            state={
                "model": model,
                "kimi_version": self.kimi_version,
                "effective_config_hash": invocation.effective_config_hash,
                "kimi_home": str(invocation.kimi_home),
                "profile_root": str(controlled_profile.root),
            },
        )

    def start(self, prepared_run: PreparedRun) -> AgentProcess:
        return SubprocessAgentProcess.spawn(prepared_run)

    def stream_events(self, process: AgentProcess) -> Iterator[RawEvent]:
        for line in process.iter_stdout_lines():
            yield RawEvent(
                data=line,
                received_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
            )

    def cancel(self, process: AgentProcess, reason: str) -> CancelResult:
        return process.terminate_group(reason, grace_seconds=self.cancel_grace_seconds)

    def collect(self, prepared_run: PreparedRun) -> CandidateResult:
        has_agent_output, has_resume_hint, session_id = _stdout_summary(
            prepared_run.control_dir / "stdout.log"
        )
        result = collect_from_control_dir(prepared_run, session_id=session_id)
        exit_data = _read_control_json(prepared_run.control_dir / "exit.json")
        if exit_data is not None and exit_data.get("start_failed"):
            return replace(result, delivery="not_sent", native_status="failed")
        if exit_data is None:
            return replace(result, delivery="confirmed", native_status="unknown")
        if exit_data.get("cancelled") or exit_data.get("signal") is not None:
            return replace(result, delivery="confirmed", native_status="interrupted")

        exit_code = exit_data.get("exit_code")
        if exit_code is not None and exit_code != 0:
            if not has_agent_output and not has_resume_hint:
                error = _stderr_tail(prepared_run.control_dir / "stderr.log")
                return replace(
                    result,
                    delivery="not_sent",
                    native_status="failed",
                    native_error=f"model_unavailable: {error}",
                )
            return replace(result, delivery="confirmed", native_status="failed")
        if exit_code == 0:
            return replace(result, delivery="confirmed", native_status="completed")
        return replace(result, delivery="confirmed")

    def collect_usage(self, prepared_run: PreparedRun) -> UsageRecords:
        session_id = _stdout_summary(prepared_run.control_dir / "stdout.log")[2]
        return collect_kimi_usage(prepared_run, session_id=session_id)

    def usage_source_files(self, prepared_run: PreparedRun) -> tuple[tuple[str, Path], ...]:
        session_id = _stdout_summary(prepared_run.control_dir / "stdout.log")[2]
        return find_kimi_usage_source_files(prepared_run, session_id=session_id)

    def collect_cost(self, prepared_run: PreparedRun) -> AgentCostReport | Unsupported:
        status = self._capabilities.query(Capability.supports_cost_report)
        assert isinstance(status, Unsupported)
        return status

    def account_snapshot(self) -> AccountSnapshot | Unsupported:
        status = self._capabilities.query(Capability.supports_account_snapshot)
        assert isinstance(status, Unsupported)
        return status


def build_kimi_run_config(
    adapter: KimiAdapter,
    *,
    model: str,
    comparison_group_id: str | None = None,
    run_order: int | None = None,
    price_book_version: str | None = None,
    lifecycle_stage: str = "implementation",
) -> RunConfig:
    profile = load_kimi_profile(adapter.profile_root)
    return RunConfig(
        agent_type=adapter.name,
        requested_model=model,
        mode=None,
        agent_version=adapter.kimi_version,
        adapter_version=adapter.version,
        effective_config_hash=effective_config_hash(
            profile, model=model, kimi_version=adapter.kimi_version
        ),
        price_book_version=price_book_version,
        lifecycle_stage=lifecycle_stage,
        comparison_group_id=comparison_group_id,
        run_order=run_order,
    )


__all__ = ["KimiAdapter", "build_kimi_run_config", "detect_kimi_version"]
