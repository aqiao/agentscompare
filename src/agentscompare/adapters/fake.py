"""不调用真实 Agent 的脚本化 Adapter。"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn

from agentscompare.adapters.process import SubprocessAgentProcess, collect_from_control_dir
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
    UsageRecord,
    UsageRecords,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.sandbox import Sandbox, sandbox_env

SCENARIOS: dict[str, dict[str, Any]] = {
    "success": {
        "steps": [
            {"op": "write_file", "path": "hello.txt", "content": "hello\n"},
            {"op": "emit", "event": {"message": "fake started"}},
            {"op": "emit", "event": {"message": "fake finished"}},
            {"op": "exit", "code": 0},
        ]
    },
    "error": {
        "steps": [
            {"op": "emit", "event": {"message": "fake failed"}},
            {"op": "stderr", "line": "fake agent error"},
            {"op": "exit", "code": 3},
        ]
    },
    "timeout": {
        "steps": [
            {"op": "write_file", "path": "partial.txt", "content": "partial\n"},
            {"op": "emit", "event": {"message": "fake waiting"}},
            {"op": "hang"},
        ]
    },
    "start_failure": {"steps": [], "start_failure": True},
    "garbage": {
        "steps": [
            {"op": "emit_raw", "line": "this is not json"},
            {"op": "exit", "code": 0},
        ]
    },
}

_STEP_FIELDS = {
    "write_file": ({"op", "path", "content"}, {"op", "path", "content"}),
    "delete_file": ({"op", "path"}, {"op", "path"}),
    "emit": ({"op", "event"}, {"op", "event"}),
    "emit_raw": ({"op", "line"}, {"op", "line"}),
    "stderr": ({"op", "line"}, {"op", "line"}),
    "sleep": ({"op", "seconds"}, {"op", "seconds"}),
    "hang": ({"op", "ignore_sigterm"}, {"op"}),
    "exit": ({"op", "code"}, {"op", "code"}),
}
_USAGE_FIELDS = {
    "channel",
    "unit",
    "kind",
    "quantity",
    "model",
    "source_ref",
    "parser_version",
}


def _scenario_invalid(message: str, details: dict[str, Any] | None = None) -> NoReturn:
    raise AgentsCompareError("fake_scenario_invalid", message, details)


def _validate_utf8(value: Any) -> None:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise AgentsCompareError(
                "fake_scenario_invalid", "Fake 场景字符串必须是有效 UTF-8"
            ) from exc
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _validate_utf8(key)
            _validate_utf8(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _validate_utf8(item)


def _relative_path(value: Any, *, step: int) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        _scenario_invalid("Fake 文件路径必须是非空字符串", {"step": step})
    path = Path(value)
    if path.is_absolute() or path == Path(".") or ".." in path.parts:
        _scenario_invalid("Fake 文件路径必须是 repo 内不含 .. 的相对路径", {"step": step})
    return value


def _validate_step(value: Any, index: int) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _scenario_invalid("Fake 场景步骤必须是 JSON object", {"step": index})
    step = dict(value)
    operation = step.get("op")
    if not isinstance(operation, str) or operation not in _STEP_FIELDS:
        _scenario_invalid("Fake 场景包含未知 op", {"step": index, "op": operation})
    allowed, required = _STEP_FIELDS[operation]
    missing = sorted(required - step.keys())
    extra = sorted(step.keys() - allowed)
    if missing or extra:
        _scenario_invalid(
            "Fake 场景步骤字段不完整或包含未知字段",
            {"step": index, "missing": missing, "extra": extra},
        )

    normalized = dict(step)
    if operation in {"write_file", "delete_file"}:
        _relative_path(step["path"], step=index)
    if operation == "write_file" and not isinstance(step["content"], str):
        _scenario_invalid("write_file.content 必须是字符串", {"step": index})
    if operation == "emit":
        if not isinstance(step["event"], dict):
            _scenario_invalid("emit.event 必须是 JSON object", {"step": index})
        try:
            json.dumps(step["event"], ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            _scenario_invalid("emit.event 必须是可序列化的 JSON object", {"step": index})
            raise AssertionError("unreachable") from exc
    if operation in {"emit_raw", "stderr"}:
        line = step["line"]
        if not isinstance(line, str) or "\n" in line or "\r" in line:
            _scenario_invalid(f"{operation}.line 必须是不含换行的字符串", {"step": index})
    if operation == "sleep":
        seconds = step["seconds"]
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not math.isfinite(seconds)
            or seconds < 0
        ):
            _scenario_invalid("sleep.seconds 必须是非负有限数字", {"step": index})
    if operation == "hang":
        ignore_sigterm = step.get("ignore_sigterm", False)
        if not isinstance(ignore_sigterm, bool):
            _scenario_invalid("hang.ignore_sigterm 必须是布尔值", {"step": index})
        normalized["ignore_sigterm"] = ignore_sigterm
    if operation == "exit" and (
        isinstance(step["code"], bool) or not isinstance(step["code"], int)
    ):
        _scenario_invalid("exit.code 必须是整数", {"step": index})
    return normalized


def _usage_record(value: Any, index: int) -> UsageRecord:
    if not isinstance(value, Mapping):
        _scenario_invalid("Fake usage 项必须是 JSON object", {"usage": index})
    data = dict(value)
    missing = sorted({"unit", "kind", "quantity"} - data.keys())
    extra = sorted(data.keys() - _USAGE_FIELDS)
    if missing or extra:
        _scenario_invalid(
            "Fake usage 项字段不完整或包含未知字段",
            {"usage": index, "missing": missing, "extra": extra},
        )
    unit = data["unit"]
    kind = data["kind"]
    quantity = data["quantity"]
    channel = data.get("channel", "stream")
    parser_version = data.get("parser_version", "fake-1")
    model = data.get("model")
    source_ref = data.get("source_ref")
    if not isinstance(unit, str) or unit != "token":
        _scenario_invalid("Fake usage.unit 只支持 token", {"usage": index})
    if not isinstance(kind, str) or not kind:
        _scenario_invalid("Fake usage.kind 必须是非空字符串", {"usage": index})
    if channel != "stream" or parser_version != "fake-1":
        _scenario_invalid("Fake usage 只能使用 stream 通道和 fake-1 解析器", {"usage": index})
    if isinstance(quantity, bool) or not isinstance(quantity, int | str):
        _scenario_invalid("Fake usage.quantity 必须是整数或十进制字符串", {"usage": index})
    if isinstance(quantity, str):
        try:
            decimal = Decimal(quantity)
        except InvalidOperation as exc:
            raise AgentsCompareError(
                "fake_scenario_invalid",
                "Fake usage.quantity 必须是十进制字符串",
                {"usage": index},
            ) from exc
        if not decimal.is_finite():
            _scenario_invalid("Fake usage.quantity 必须是有限数值", {"usage": index})
    if model is not None and not isinstance(model, str):
        _scenario_invalid("Fake usage.model 必须是字符串或 null", {"usage": index})
    if source_ref is not None and not isinstance(source_ref, str):
        _scenario_invalid("Fake usage.source_ref 必须是字符串或 null", {"usage": index})
    return UsageRecord(
        channel="stream",
        unit=unit,
        kind=kind,
        quantity=quantity,
        model=model,
        source_ref=source_ref,
        parser_version="fake-1",
    )


def _resolve_scenario_path(repo_dir: Path, relative_path: str) -> Path:
    try:
        repo = repo_dir.resolve()
        resolved = (repo / relative_path).resolve()
        resolved.relative_to(repo)
    except (OSError, RuntimeError, ValueError) as exc:
        raise AgentsCompareError(
            "fake_scenario_invalid",
            f"Fake 文件路径越出 repo：{relative_path}",
            {"path": relative_path},
        ) from exc
    return resolved


def _write_scenario(path: Path, scenario: FakeScenario) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=".scenario.", suffix=".tmp"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(scenario.to_dict(), stream, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
        os.replace(temporary_path, path)
        path.chmod(0o600)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class FakeScenario:
    session_id: str | None
    steps: tuple[Mapping[str, Any], ...]
    usage: tuple[UsageRecord, ...] | None = None
    start_failure: bool = False

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> FakeScenario:
        _validate_utf8(value)
        if not isinstance(value, Mapping):
            _scenario_invalid("Fake 场景必须是 JSON object")
        data = dict(value)
        allowed = {"session_id", "steps", "usage", "start_failure"}
        extra = sorted(data.keys() - allowed)
        if "steps" not in data or extra:
            _scenario_invalid(
                "Fake 场景缺少 steps 或包含未知字段",
                {"missing": [] if "steps" in data else ["steps"], "extra": extra},
            )
        session_id = data.get("session_id")
        if session_id is not None and not isinstance(session_id, str):
            _scenario_invalid("Fake session_id 必须是字符串或 null")
        raw_steps = data["steps"]
        if not isinstance(raw_steps, list):
            _scenario_invalid("Fake steps 必须是数组")
        steps = tuple(_validate_step(step, index) for index, step in enumerate(raw_steps))
        raw_usage = data.get("usage")
        if raw_usage is not None and not isinstance(raw_usage, list):
            _scenario_invalid("Fake usage 必须是数组或 null")
        usage = (
            None
            if raw_usage is None
            else tuple(_usage_record(record, index) for index, record in enumerate(raw_usage))
        )
        start_failure = data.get("start_failure", False)
        if not isinstance(start_failure, bool):
            _scenario_invalid("Fake start_failure 必须是布尔值")
        return cls(
            session_id=session_id,
            steps=steps,
            usage=usage,
            start_failure=start_failure,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "steps": [dict(step) for step in self.steps],
            "usage": None if self.usage is None else [record.to_dict() for record in self.usage],
            "start_failure": self.start_failure,
        }


def _cost_report(value: Mapping[str, Any]) -> AgentCostReport:
    data = dict(value)
    if set(data) != {"amount", "currency", "source"} or not all(
        isinstance(item, str) and item for item in data.values()
    ):
        raise AgentsCompareError(
            "fake_cost_invalid", "Fake cost 必须包含非空 amount、currency、source"
        )
    try:
        amount = Decimal(data["amount"])
    except InvalidOperation as exc:
        raise AgentsCompareError(
            "fake_cost_invalid", "Fake cost.amount 必须是十进制字符串"
        ) from exc
    if not amount.is_finite():
        raise AgentsCompareError("fake_cost_invalid", "Fake cost.amount 必须是有限数值")
    return AgentCostReport(amount=data["amount"], currency=data["currency"], source=data["source"])


class FakeAdapter:
    name = "fake"
    version = "1"

    def __init__(
        self,
        scenario: FakeScenario | Mapping[str, Any] | str = "success",
        *,
        unsupported: Mapping[Capability, str] | None = None,
        cost: Mapping[str, Any] | None = None,
    ) -> None:
        if isinstance(scenario, FakeScenario):
            self.scenario = scenario
        elif isinstance(scenario, str):
            try:
                scenario_data = SCENARIOS[scenario]
            except KeyError as exc:
                raise AgentsCompareError(
                    "fake_scenario_invalid", f"未知内置 Fake 场景：{scenario}"
                ) from exc
            self.scenario = FakeScenario.from_dict(scenario_data)
        else:
            self.scenario = FakeScenario.from_dict(scenario)

        self._cost = None if cost is None else _cost_report(cost)
        features = {
            capability: Supported(capability)
            for capability in Capability
            if capability
            not in {Capability.supports_cost_report, Capability.supports_account_snapshot}
        }
        features[Capability.supports_cost_report] = (
            Supported(Capability.supports_cost_report)
            if self._cost is not None
            else Unsupported(
                Capability.supports_cost_report, "fake adapter does not report cost"
            )
        )
        features[Capability.supports_account_snapshot] = Unsupported(
            Capability.supports_account_snapshot, "fake adapter has no account"
        )
        for capability, reason in (unsupported or {}).items():
            if not isinstance(capability, Capability):
                raise AgentsCompareError(
                    "fake_capability_invalid", "Fake 不支持的能力键必须是 Capability"
                )
            features[capability] = Unsupported(capability, reason)
        usage_supported = isinstance(
            features[Capability.supports_usage_report], Supported
        )
        self._capabilities = AgentCapabilities(
            features=features,
            usage_units=frozenset({"token"}) if usage_supported else frozenset(),
            usage_channels=frozenset({"stream"}) if usage_supported else frozenset(),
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
            (bool(run_spec.requested_model), Capability.supports_model_selection),
            (run_spec.mode == "plan", Capability.supports_plan_mode),
            (policy.read_only, Capability.supports_read_only_mode),
            (bool(policy.permission_policy), Capability.supports_permission_policy),
            (profile.path is not None, Capability.supports_clean_profile),
        )
        for required, capability in requirements:
            status = self._capabilities.query(capability)
            if required and isinstance(status, Unsupported):
                return status

        for index, step in enumerate(self.scenario.steps):
            if step["op"] in {"write_file", "delete_file"}:
                try:
                    _resolve_scenario_path(sandbox.repo_dir, step["path"])
                except AgentsCompareError as exc:
                    if exc.details is not None:
                        exc.details["step"] = index
                    raise

        control_dir = sandbox.path / "adapter"
        control_dir.mkdir(mode=0o700, exist_ok=True)
        control_dir.chmod(0o700)
        scenario_path = control_dir / "scenario.json"
        _write_scenario(scenario_path, self.scenario)
        argv = (
            sys.executable,
            "-m",
            "agentscompare.adapters.fake_agent",
            str(scenario_path),
        )
        if self.scenario.start_failure:
            argv = (str(control_dir / "missing-fake-agent"), *argv[1:])
        return PreparedRun(
            run_spec=run_spec,
            adapter_name=self.name,
            adapter_version=self.version,
            sandbox=sandbox,
            argv=argv,
            env=sandbox_env(sandbox),
            cwd=sandbox.repo_dir,
            control_dir=control_dir,
            converter_name="generic-jsonl",
            state={"session_id": self.scenario.session_id},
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
        return process.terminate_group(reason, grace_seconds=0.2)

    def collect(self, prepared_run: PreparedRun) -> CandidateResult:
        session_id = prepared_run.state.get("session_id", self.scenario.session_id)
        return collect_from_control_dir(prepared_run, session_id=session_id)

    def collect_usage(self, prepared_run: PreparedRun) -> UsageRecords | Unsupported:
        status = self._capabilities.query(Capability.supports_usage_report)
        if isinstance(status, Unsupported):
            return status
        return UsageRecords(self.scenario.usage or ())

    def collect_cost(self, prepared_run: PreparedRun) -> AgentCostReport | Unsupported:
        status = self._capabilities.query(Capability.supports_cost_report)
        if isinstance(status, Unsupported):
            return status
        if self._cost is None:
            raise AgentsCompareError("fake_cost_invalid", "Fake 支持费用上报时缺少 cost 配置")
        return self._cost

    def account_snapshot(self) -> AccountSnapshot | Unsupported:
        status = self._capabilities.query(Capability.supports_account_snapshot)
        if isinstance(status, Unsupported):
            return status
        raise AgentsCompareError("fake_account_invalid", "Fake 没有账户快照配置")


__all__ = ["SCENARIOS", "FakeAdapter", "FakeScenario"]
