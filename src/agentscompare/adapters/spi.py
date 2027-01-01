"""Agent Adapter 的稳定接口、能力声明与注册表。"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

from agentscompare.errors import AgentsCompareError
from agentscompare.sandbox import Sandbox

ADAPTER_SPI_VERSION = "1"

USAGE_UNITS = frozenset({"token", "credit", "quota_pct"})
USAGE_CHANNELS = frozenset({"stream", "otel", "session_file"})

FORBIDDEN_QUALITY_FIELDS = frozenset(
    {
        "passed",
        "pass",
        "success",
        "succeeded",
        "successful",
        "correct",
        "is_correct",
        "quality",
        "score",
        "grade",
        "verdict",
        "evaluation",
        "evaluation_status",
        "tests_passed",
        "test_result",
        "task_completed",
        "accepted",
    }
)


class Capability(StrEnum):
    supports_headless = "supports_headless"
    supports_stream_events = "supports_stream_events"
    supports_model_selection = "supports_model_selection"
    supports_plan_mode = "supports_plan_mode"
    supports_session_resume = "supports_session_resume"
    supports_usage_report = "supports_usage_report"
    supports_cost_report = "supports_cost_report"
    supports_account_snapshot = "supports_account_snapshot"
    supports_read_only_mode = "supports_read_only_mode"
    supports_permission_policy = "supports_permission_policy"
    supports_clean_profile = "supports_clean_profile"


@dataclass(frozen=True)
class Supported:
    capability: Capability
    status: Literal["supported"] = "supported"

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status}


@dataclass(frozen=True)
class Unsupported:
    capability: Capability
    reason: str
    status: Literal["unsupported"] = "unsupported"

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise AgentsCompareError(
                "adapter_unsupported_reason_required",
                f"能力 {self.capability.value} 不支持时必须提供原因",
                {"capability": self.capability.value},
            )

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason}


CapabilityStatus = Supported | Unsupported


@dataclass(frozen=True)
class AgentCapabilities:
    features: Mapping[Capability, CapabilityStatus]
    usage_units: frozenset[str]
    usage_channels: frozenset[str]

    def __post_init__(self) -> None:
        missing = [capability.value for capability in Capability if capability not in self.features]
        if missing:
            raise AgentsCompareError(
                "adapter_capability_undeclared",
                f"Adapter 未声明全部能力，缺少：{', '.join(missing)}",
                {"missing": missing},
            )
        for capability, status in self.features.items():
            if not isinstance(status, Supported | Unsupported) or status.capability != capability:
                raise AgentsCompareError(
                    "adapter_capability_invalid",
                    f"能力声明的键和值不一致：{capability}",
                    {"capability": str(capability)},
                )

        object.__setattr__(self, "usage_units", frozenset(self.usage_units))
        object.__setattr__(self, "usage_channels", frozenset(self.usage_channels))
        if not self.usage_units <= USAGE_UNITS:
            raise AgentsCompareError(
                "adapter_capability_invalid",
                "Adapter 声明了未知的用量单位",
                {"usage_units": sorted(self.usage_units - USAGE_UNITS)},
            )
        if not self.usage_channels <= USAGE_CHANNELS:
            raise AgentsCompareError(
                "adapter_capability_invalid",
                "Adapter 声明了未知的用量通道",
                {"usage_channels": sorted(self.usage_channels - USAGE_CHANNELS)},
            )

        usage = self.features[Capability.supports_usage_report]
        if isinstance(usage, Supported):
            if not self.usage_units or not self.usage_channels:
                raise AgentsCompareError(
                    "adapter_capability_invalid",
                    "支持用量上报时，用量单位和通道都不能为空",
                    {"capability": Capability.supports_usage_report.value},
                )
        elif self.usage_units or self.usage_channels:
            raise AgentsCompareError(
                "adapter_capability_invalid",
                "不支持用量上报时，用量单位和通道都必须为空",
                {"capability": Capability.supports_usage_report.value},
            )

    def query(self, capability: Capability) -> CapabilityStatus:
        return self.features[capability]

    def is_supported(self, capability: Capability) -> bool:
        return isinstance(self.query(capability), Supported)

    def to_dict(self) -> dict[str, Any]:
        return {
            "features": {
                capability.value: self.features[capability].to_dict()
                for capability in Capability
            },
            "usage_units": sorted(self.usage_units),
            "usage_channels": sorted(self.usage_channels),
        }


@dataclass(frozen=True)
class RunSpec:
    run_id: str
    task_id: str
    task_version: int
    prompt: str
    requested_model: str | None
    mode: str | None
    timeout_seconds: float | None


@dataclass(frozen=True)
class ExecutionPolicy:
    read_only: bool = False
    allowed_tools: tuple[str, ...] = ()
    permission_policy: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class AgentProfile:
    name: str
    path: Path | None = None
    effective_config_hash: str | None = None


@dataclass(frozen=True)
class PreparedRun:
    run_spec: RunSpec
    adapter_name: str
    adapter_version: str
    sandbox: Sandbox
    argv: tuple[str, ...]
    env: Mapping[str, str]
    cwd: Path
    control_dir: Path
    converter_name: str
    state: Mapping[str, Any]


@dataclass(frozen=True)
class RawEvent:
    data: bytes
    received_at: str

    def to_dict(self) -> dict[str, Any]:
        return {"received_at": self.received_at}


@dataclass(frozen=True)
class CancelResult:
    reason: str
    requested_at: str
    signal_sent: Literal["SIGTERM", "SIGKILL"] | None
    already_exited: bool
    exit_code: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "requested_at": self.requested_at,
            "signal_sent": self.signal_sent,
            "already_exited": self.already_exited,
            "exit_code": self.exit_code,
        }


@dataclass(frozen=True)
class CandidateResult:
    run_id: str
    delivery: Literal["not_sent", "confirmed", "unknown"]
    native_status: Literal["completed", "failed", "interrupted", "unknown"]
    agent_session_id: str | None
    exit_code: int | None
    native_error: str | None
    workspace_dir: Path
    patch_ref: str | None
    started_at: str | None
    ended_at: str | None
    wall_clock_ms: int | None
    startup_ms: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "delivery": self.delivery,
            "native_status": self.native_status,
            "agent_session_id": self.agent_session_id,
            "exit_code": self.exit_code,
            "native_error": self.native_error,
            "workspace_dir": str(self.workspace_dir),
            "patch_ref": self.patch_ref,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "wall_clock_ms": self.wall_clock_ms,
            "startup_ms": self.startup_ms,
        }


@dataclass(frozen=True)
class UsageRecord:
    channel: str
    unit: str
    kind: str
    quantity: int | str
    model: str | None
    source_ref: str | None
    parser_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "unit": self.unit,
            "kind": self.kind,
            "quantity": self.quantity,
            "model": self.model,
            "source_ref": self.source_ref,
            "parser_version": self.parser_version,
        }


@dataclass(frozen=True)
class UsageRecords:
    records: tuple[UsageRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"records": [record.to_dict() for record in self.records]}


@dataclass(frozen=True)
class AgentCostReport:
    amount: str
    currency: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {"amount": self.amount, "currency": self.currency, "source": self.source}


@dataclass(frozen=True)
class AccountSnapshot:
    captured_at: str
    data: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"captured_at": self.captured_at, "data": dict(self.data)}


class AgentProcess(Protocol):
    pid: int
    pgid: int
    started_at: str
    prepared: PreparedRun

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int | None: ...

    def iter_stdout_lines(self) -> Iterator[bytes]: ...

    def terminate_group(self, reason: str, grace_seconds: float = 5.0) -> CancelResult: ...


class AgentAdapter(Protocol):
    name: str
    version: str

    def capabilities(self) -> AgentCapabilities: ...

    def prepare(
        self,
        run_spec: RunSpec,
        sandbox: Sandbox,
        policy: ExecutionPolicy,
        profile: AgentProfile,
    ) -> PreparedRun | Unsupported: ...

    def start(self, prepared_run: PreparedRun) -> AgentProcess: ...

    def stream_events(self, process: AgentProcess) -> Iterator[RawEvent]: ...

    def cancel(self, process: AgentProcess, reason: str) -> CancelResult: ...

    def collect(self, prepared_run: PreparedRun) -> CandidateResult: ...

    def collect_usage(self, prepared_run: PreparedRun) -> UsageRecords | Unsupported: ...

    def collect_cost(self, prepared_run: PreparedRun) -> AgentCostReport | Unsupported: ...

    def account_snapshot(self) -> AccountSnapshot | Unsupported: ...


def find_quality_fields(obj: Any) -> list[str]:
    """返回结果对象中所有禁止的质量判断字段路径。"""

    matches: list[str] = []

    def visit(value: Any, path: str) -> None:
        if is_dataclass(value) and not isinstance(value, type):
            for field in fields(value):
                field_path = f"{path}.{field.name}" if path else field.name
                if field.name in FORBIDDEN_QUALITY_FIELDS:
                    matches.append(field_path)
                visit(getattr(value, field.name), field_path)
        elif isinstance(value, Mapping):
            for key, item in value.items():
                key_path = f"{path}.{key}" if path else str(key)
                if key in FORBIDDEN_QUALITY_FIELDS:
                    matches.append(key_path)
                visit(item, key_path)
        elif isinstance(value, list | tuple):
            for index, item in enumerate(value):
                visit(item, f"{path}[{index}]")

    visit(obj, "")
    return matches


AdapterFactory = Callable[..., AgentAdapter]
_adapter_factories: dict[str, AdapterFactory] = {}
_lazy_adapters = {
    "fake": "agentscompare.adapters.fake:FakeAdapter",
    "kimi": "agentscompare.adapters.kimi:KimiAdapter",
}


def register_adapter(name: str, factory: AdapterFactory) -> None:
    if name in _adapter_factories or name in _lazy_adapters:
        raise AgentsCompareError(
            "adapter_already_registered",
            f"Adapter 已注册：{name}",
            {"agent_type": name},
        )
    _adapter_factories[name] = factory


def get_adapter(name: str, **options: Any) -> AgentAdapter:
    if name not in _adapter_factories and name in _lazy_adapters:
        module_name, attribute = _lazy_adapters[name].split(":", 1)
        module = importlib.import_module(module_name)
        _adapter_factories[name] = getattr(module, attribute)
    try:
        factory = _adapter_factories[name]
    except KeyError as exc:
        raise AgentsCompareError(
            "unknown_adapter",
            f"未知 Adapter：{name}",
            {"agent_type": name},
        ) from exc
    return factory(**options)


__all__ = [
    "ADAPTER_SPI_VERSION",
    "FORBIDDEN_QUALITY_FIELDS",
    "USAGE_CHANNELS",
    "USAGE_UNITS",
    "AccountSnapshot",
    "AgentAdapter",
    "AgentCapabilities",
    "AgentCostReport",
    "AgentProfile",
    "AgentProcess",
    "CancelResult",
    "CandidateResult",
    "Capability",
    "CapabilityStatus",
    "ExecutionPolicy",
    "PreparedRun",
    "RawEvent",
    "RunSpec",
    "Supported",
    "Unsupported",
    "UsageRecord",
    "UsageRecords",
    "find_quality_fields",
    "get_adapter",
    "register_adapter",
]
