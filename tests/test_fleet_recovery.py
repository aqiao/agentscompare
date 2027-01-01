import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
import fleet_recovery as recovery  # noqa: E402


def load_scheduler():
    path = SCRIPT_DIR / "fleet_scheduler.py"
    spec = importlib.util.spec_from_file_location("fleet_scheduler_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("fatal: destination path '/x/repo' already exists", recovery.CATEGORY_WORKSPACE),
        ("! [rejected] branch -> branch (non-fast-forward)", recovery.CATEGORY_GIT_DIVERGED),
        ("HTTP 429 too many requests", recovery.CATEGORY_INFRA),
        ("ssh: connect to host: Connection timed out", recovery.CATEGORY_INFRA),
        ("HTTP 401 Bad credentials", recovery.CATEGORY_AUTH_BUDGET),
        ("BUDGET_EXCEEDED: issue #3 credits limit", recovery.CATEGORY_AUTH_BUDGET),
        ("LOCAL_GATE_FAILED: `uv run pytest -q` failed", recovery.CATEGORY_CODE_GATE),
        ("some never seen weird error", recovery.CATEGORY_UNKNOWN),
    ],
)
def test_classify_error(message, expected):
    assert recovery.classify_error(message) == expected


def test_filter_review_drops_meta_and_non_required_ci_findings():
    review = {
        "verdict": "REQUEST_CHANGES",
        "summary": "metadata issues",
        "findings": [
            {"severity": "major", "file": "", "reason": "commit message 缺 Plan-Item"},
            {"severity": "major", "file": "PR", "reason": "PR 标题格式不对"},
            {"severity": "minor", "file": "", "reason": "Plan Coverage 检查失败"},
        ],
    }

    filtered = recovery.filter_review(review, ["src/agentscompare/artifacts.py"])

    assert filtered["verdict"] == "APPROVE"
    assert filtered["findings"] == []
    assert filtered["filtered_findings"] == 3


def test_filter_review_keeps_real_code_bug():
    review = {
        "verdict": "REQUEST_CHANGES",
        "summary": "real bug",
        "findings": [
            {"severity": "blocker", "file": "src/store.py", "reason": "事务未回滚"},
            {"severity": "major", "file": "分支名", "reason": "分支名不符合 plan/ 前缀"},
        ],
    }

    filtered = recovery.filter_review(review, ["src/store.py"])

    assert filtered["verdict"] == "REQUEST_CHANGES"
    assert len(filtered["findings"]) == 1
    assert filtered["findings"][0]["file"] == "src/store.py"


def test_parse_usage_formats():
    assert recovery.parse_kiro_credits("info...\n▸ Credits: 0.25 • Time: 2s\n") == 0.25

    jsonl = "\n".join(
        [
            '{"id": "m1", "message": {"usage": {"input_tokens": 100, "output_tokens": 20}}}',
            '{"id": "m1", "message": {"usage": {"input_tokens": 100, "output_tokens": 20}}}',
            '{"id": "m2", "usage": {"input_tokens": 50, "output_tokens": 30}}',
            "not json",
        ]
    )
    usage = recovery.parse_kimi_usage(jsonl)
    assert usage["input_tokens"] == 150
    assert usage["output_tokens"] == 50


def test_recovery_chain_prioritizes_code_gate_over_infra():
    chain = recovery.default_recovery_chain()
    decision = chain.decide(
        "LOCAL_GATE_FAILED: pytest failed\ntimeout waiting for fixture",
        recovery.CATEGORY_CODE_GATE,
        1,
    )
    assert decision.action == "agent_feedback"
    assert "ruff/pytest" in decision.feedback


def test_run_program_stage_retries_infra_without_rerunning_cached_llm(monkeypatch):
    fleet = load_scheduler()
    monkeypatch.setattr(fleet.time, "sleep", lambda seconds: None)
    incidents = []
    attempts = {"n": 0}

    def flaky_stage():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("HTTP 503 Service Unavailable")
        return "done"

    result = fleet.run_program_stage(
        "ci",
        flaky_stage,
        lambda stage, category, decision, error: incidents.append(
            (stage, category, decision.action)
        ),
    )

    assert result == "done"
    assert attempts["n"] == 3
    assert len(incidents) == 2
    assert incidents[0][1] == "infra"
    assert incidents[0][2] == "retry_stage"


def test_store_budget_and_incident_tables(tmp_path):
    fleet = load_scheduler()
    store = fleet.Store(tmp_path / "state.db")
    store.record_budget(7, "backend", {"credits": 0, "input_tokens": 1000, "output_tokens": 200})
    store.record_budget(7, "reviewer", {"credits": 3.5, "input_tokens": 0, "output_tokens": 0})

    totals = store.issue_budget_totals(7)
    assert totals["input_tokens"] == 1000
    assert totals["output_tokens"] == 200
    assert totals["credits"] == 3.5

    window = store.window_budget_totals("2000-01-01T00:00:00+00:00")
    assert window["credits"] == 3.5

    store.record_incident(7, "t1", "infra", "retry_stage", "sig", "HTTP 503")
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 1


def test_no_changes_classification_and_rule_gives_explicit_feedback():
    category = recovery.classify_error("命令失败（1）：ssh\nerror: backend Agent 没有产生新提交")
    assert category == recovery.CATEGORY_NO_CHANGES
    decision = recovery.default_recovery_chain().decide("backend Agent 没有产生新提交", category, 1)
    assert decision.action == "agent_feedback"
    assert "无人值守" in decision.feedback
    assert "kimi-probe" in decision.feedback or "写入" in decision.feedback


def test_no_progress_stall_state_transitions():
    a = recovery.attempt_progress_signature("tree1", "outcome A")
    assert recovery.next_stall_state(None, 0, a) == (0, False)
    assert recovery.next_stall_state(a, 0, a) == (1, True)
    b = recovery.attempt_progress_signature("tree2", "outcome A")
    assert b != a
    assert recovery.next_stall_state(a, 0, b) == (0, False)
