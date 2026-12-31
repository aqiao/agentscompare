import re
from pathlib import Path

import pytest

from agentscompare.errors import AgentsCompareError
from agentscompare.run_state import (
    ALLOWED_TRANSITIONS,
    RETRYABLE_STATUSES,
    RUN_STATUSES,
    TERMINAL_STATUSES,
    is_terminal,
    validate_transition,
)

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TRANSITIONS = {
    "created": frozenset({"preparing", "failed", "cancelled"}),
    "preparing": frozenset({"running", "failed", "timed_out", "cancelled"}),
    "running": frozenset({"collecting", "failed"}),
    "collecting": frozenset({"succeeded", "failed", "timed_out", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "timed_out": frozenset(),
    "cancelled": frozenset(),
}
ALL_STATUS_PAIRS = [(current, target) for current in RUN_STATUSES for target in RUN_STATUSES]


def assert_error(code: str, current: str, target: str) -> None:
    with pytest.raises(AgentsCompareError) as exc_info:
        validate_transition(current, target)
    assert exc_info.value.code == code
    assert current in exc_info.value.message
    assert target in exc_info.value.message


def test_statuses_match_run_table_check_constraint():
    migration = (ROOT / "src/agentscompare/store/sql/0001_phase_a.sql").read_text(
        encoding="utf-8"
    )
    run_table_match = re.search(r"CREATE TABLE run \((.*?)\n\);", migration, re.DOTALL)
    assert run_table_match is not None
    status_check_match = re.search(
        r"status TEXT NOT NULL CHECK \(status IN \((.*?)\)\)",
        run_table_match.group(1),
        re.DOTALL,
    )
    assert status_check_match is not None
    sql_statuses = tuple(re.findall(r"'([^']+)'", status_check_match.group(1)))

    assert RUN_STATUSES == sql_statuses


def test_transition_constants_match_contract():
    assert ALLOWED_TRANSITIONS == EXPECTED_TRANSITIONS
    assert TERMINAL_STATUSES == frozenset({"succeeded", "failed", "timed_out", "cancelled"})
    assert RETRYABLE_STATUSES == frozenset({"failed", "timed_out", "cancelled"})


@pytest.mark.plan("A-06-AC2")
@pytest.mark.parametrize(("current", "target"), ALL_STATUS_PAIRS)
def test_every_status_pair(current: str, target: str):
    if target in EXPECTED_TRANSITIONS[current]:
        validate_transition(current, target)
    else:
        assert_error("run_invalid_transition", current, target)
        with pytest.raises(AgentsCompareError) as exc_info:
            validate_transition(current, target)
        assert exc_info.value.details == {"from": current, "to": target}


@pytest.mark.parametrize(
    ("current", "target"),
    [("unknown", "created"), ("created", "unknown"), ("unknown", "also_unknown")],
)
def test_unknown_status_is_rejected(current: str, target: str):
    assert_error("run_invalid_status", current, target)


@pytest.mark.parametrize("status", [*RUN_STATUSES, "unknown"])
def test_is_terminal(status: str):
    assert is_terminal(status) is (status in {"succeeded", "failed", "timed_out", "cancelled"})
