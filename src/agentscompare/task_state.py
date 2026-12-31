from typing import Literal

from agentscompare.errors import AgentsCompareError

TASK_STATUSES = (
    "draft",
    "ready",
    "running",
    "verifying",
    "review",
    "done",
    "failed",
    "blocked",
    "cancelled",
)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"ready", "cancelled"}),
    "ready": frozenset({"running", "blocked", "cancelled"}),
    "running": frozenset({"verifying", "failed", "blocked", "cancelled"}),
    "verifying": frozenset({"review", "failed", "blocked", "cancelled"}),
    "review": frozenset({"done", "failed", "blocked", "cancelled"}),
    "done": frozenset(),
    "failed": frozenset({"ready", "cancelled"}),
    "blocked": frozenset({"ready", "cancelled"}),
    "cancelled": frozenset(),
}

TERMINAL_STATUSES = frozenset({"done", "cancelled"})


def is_terminal(status: str) -> bool:
    return status in TERMINAL_STATUSES


def validate_transition(
    current: str,
    target: str,
    *,
    trigger: Literal["system", "approve"] = "system",
) -> None:
    if current not in TASK_STATUSES or target not in TASK_STATUSES:
        raise AgentsCompareError(
            "task_invalid_status",
            f"未知 Task 状态：当前状态为 {current}，目标状态为 {target}",
        )

    if current == "draft" and target == "ready":
        if trigger == "approve":
            return
        raise AgentsCompareError(
            "task_approval_required",
            "Task 状态不能从 draft 变为 ready，请使用 `agentscompare task approve` 批准",
        )

    if trigger == "approve" or target not in ALLOWED_TRANSITIONS[current]:
        raise AgentsCompareError(
            "task_invalid_transition",
            f"Task 状态不能从 {current} 变为 {target}",
        )
