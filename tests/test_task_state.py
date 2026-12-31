import re
from pathlib import Path

import pytest

from agentscompare.errors import AgentsCompareError
from agentscompare.task_state import (
    ALLOWED_TRANSITIONS,
    TASK_STATUSES,
    TERMINAL_STATUSES,
    is_terminal,
    validate_transition,
)

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TRANSITIONS = {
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
ALL_STATUS_PAIRS = [(current, target) for current in TASK_STATUSES for target in TASK_STATUSES]


def assert_error(code: str, current: str, target: str, **kwargs: str) -> None:
    with pytest.raises(AgentsCompareError) as exc_info:
        validate_transition(current, target, **kwargs)
    assert exc_info.value.code == code
    assert current in exc_info.value.message
    assert target in exc_info.value.message


def test_statuses_match_task_table_check_constraint():
    migration = (ROOT / "src/agentscompare/store/sql/0001_phase_a.sql").read_text(
        encoding="utf-8"
    )
    task_table_match = re.search(r"CREATE TABLE task \((.*?)\n\);", migration, re.DOTALL)
    assert task_table_match is not None
    status_check_match = re.search(
        r"status TEXT NOT NULL CHECK \(status IN \((.*?)\)\)",
        task_table_match.group(1),
        re.DOTALL,
    )
    assert status_check_match is not None
    sql_statuses = tuple(re.findall(r"'([^']+)'", status_check_match.group(1)))

    assert TASK_STATUSES == sql_statuses


def test_transition_constants_match_contract():
    assert ALLOWED_TRANSITIONS == EXPECTED_TRANSITIONS
    assert TERMINAL_STATUSES == frozenset({"done", "cancelled"})


@pytest.mark.parametrize(("current", "target"), ALL_STATUS_PAIRS)
def test_every_status_pair_with_system_trigger(current: str, target: str):
    if current == "draft" and target == "ready":
        assert_error("task_approval_required", current, target)
    elif target in EXPECTED_TRANSITIONS[current]:
        validate_transition(current, target)
    else:
        assert_error("task_invalid_transition", current, target)


@pytest.mark.plan("A-05-AC2")
def test_draft_to_ready_requires_approve_trigger():
    assert_error("task_approval_required", "draft", "ready", trigger="system")
    with pytest.raises(AgentsCompareError) as exc_info:
        validate_transition("draft", "ready")
    assert "agentscompare task approve" in exc_info.value.message

    validate_transition("draft", "ready", trigger="approve")


@pytest.mark.plan("A-05-AC2")
@pytest.mark.parametrize(
    ("current", "target"),
    [pair for pair in ALL_STATUS_PAIRS if pair != ("draft", "ready")],
)
def test_approve_trigger_rejects_every_other_transition(current: str, target: str):
    assert_error("task_invalid_transition", current, target, trigger="approve")


@pytest.mark.parametrize(
    ("current", "target"),
    [("unknown", "ready"), ("draft", "unknown"), ("unknown", "also_unknown")],
)
def test_unknown_status_is_rejected(current: str, target: str):
    assert_error("task_invalid_status", current, target)


@pytest.mark.parametrize("status", [*TASK_STATUSES, "unknown"])
def test_is_terminal(status: str):
    assert is_terminal(status) is (status in {"done", "cancelled"})
