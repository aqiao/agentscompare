from agentscompare.errors import AgentsCompareError

RUN_STATUSES = (
    "created",
    "preparing",
    "running",
    "collecting",
    "succeeded",
    "failed",
    "timed_out",
    "cancelled",
)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "created": frozenset({"preparing", "failed", "cancelled"}),
    "preparing": frozenset({"running", "failed", "timed_out", "cancelled"}),
    "running": frozenset({"collecting", "failed"}),
    "collecting": frozenset({"succeeded", "failed", "timed_out", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "timed_out": frozenset(),
    "cancelled": frozenset(),
}

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
RETRYABLE_STATUSES = frozenset({"failed", "timed_out", "cancelled"})


def is_terminal(status: str) -> bool:
    return status in TERMINAL_STATUSES


def validate_transition(current: str, target: str) -> None:
    if current not in RUN_STATUSES or target not in RUN_STATUSES:
        raise AgentsCompareError(
            "run_invalid_status",
            f"未知 Run 状态：当前状态为 {current}，目标状态为 {target}",
        )

    if target not in ALLOWED_TRANSITIONS[current]:
        raise AgentsCompareError(
            "run_invalid_transition",
            f"Run 状态不能从 {current} 变为 {target}",
            {"from": current, "to": target},
        )
