import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/sequence_plan_issues.py"
SPEC = importlib.util.spec_from_file_location("sequence_plan_issues", SCRIPT)
mod = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(mod)


def test_parse_dependencies():
    body = "前文\n**依赖**: #3 (A-02)、#6 (A-05)\n后文 #99"
    assert mod.parse_dependencies(body) == [3, 6]
    assert mod.parse_dependencies("**依赖**: 无") == []


def test_topological_order_uses_issue_number_for_ties():
    issues = [
        {"number": 14, "title": "A-13", "body": "**依赖**: #9、#11、#13"},
        {"number": 5, "title": "A-04", "body": "**依赖**: #1"},
        {"number": 13, "title": "A-12", "body": "**依赖**: #12"},
        {"number": 12, "title": "A-11", "body": "**依赖**: #5"},
        {"number": 9, "title": "A-08", "body": "**依赖**: #4"},
    ]

    ordered = mod.topological_order(issues)

    assert [issue["number"] for issue in ordered] == [5, 9, 12, 13, 14]


def test_failed_issue_backoff_and_persistent_budget(monkeypatch, tmp_path):
    state_path = tmp_path / "sequencer-state.json"
    retried = []
    reported = []
    monkeypatch.setattr(mod, "retry_issue_in_db", lambda number: retried.append(number))
    monkeypatch.setattr(
        mod,
        "report_once",
        lambda repo, number, body, state: reported.append(number),
    )
    state = mod.load_state(state_path)

    first = mod.handle_failed_issue(
        3, "boom", "owner/repo", state, state_path, 2, 6, 7200, now=1000.0
    )
    assert first.startswith("backoff")
    assert retried == []

    second = mod.handle_failed_issue(
        3, "boom", "owner/repo", state, state_path, 2, 6, 7200, now=1130.0
    )
    assert "auto_retried:#3" in second
    assert retried == [3]

    reloaded = mod.load_state(state_path)
    assert reloaded["retries"]["3"] == 1

    reloaded["retries"]["3"] = 2
    mod.save_state(state_path, reloaded)
    restarted = mod.load_state(state_path)
    with pytest.raises(mod.StopSequencer, match="上限"):
        mod.handle_failed_issue(
            3, "still bad", "owner/repo", restarted, state_path, 2, 6, 7200, now=2000.0
        )
    assert reported == [3]


def test_global_retry_circuit_breaker(monkeypatch, tmp_path):
    state_path = tmp_path / "state.json"
    state = mod.load_state(state_path)
    state["retry_history"] = [1000.0 + index for index in range(6)]
    retried = []
    monkeypatch.setattr(mod, "retry_issue_in_db", lambda number: retried.append(number))
    monkeypatch.setattr(mod, "report_once", lambda *args, **kwargs: None)

    with pytest.raises(mod.StopSequencer, match="熔断"):
        mod.handle_failed_issue(
            4, "sys fail", "owner/repo", state, state_path, 2, 6, 7200, now=1100.0
        )

    assert retried == []


def test_budget_exceeded_stops_immediately_without_retry(monkeypatch, tmp_path):
    state_path = tmp_path / "state.json"
    state = mod.load_state(state_path)
    retried = []
    reported = []
    monkeypatch.setattr(mod, "retry_issue_in_db", lambda number: retried.append(number))
    monkeypatch.setattr(
        mod, "report_once", lambda repo, number, body, state: reported.append(number)
    )

    with pytest.raises(mod.StopSequencer, match="停机"):
        mod.handle_failed_issue(
            5, "BUDGET_EXCEEDED: credits", "owner/repo", state, state_path, 2, 6, 7200, now=100.0
        )

    assert retried == []
    assert reported == [5]
