from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "fleet_credit_monitor.py"
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "kimi" / "2.11.1"
SPEC = importlib.util.spec_from_file_location("fleet_credit_monitor", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


def test_parse_kiro_single_line() -> None:
    result = monitor.parse_kiro_session_credits(" ▸ Credits: 0.25 • Time: 45s")

    assert result["credits"] == pytest.approx(0.25)
    assert result["elapsed_seconds"] == 45


def test_parse_kiro_thousands_separator() -> None:
    result = monitor.parse_kiro_session_credits("Credits: 1,234.5")

    assert result["credits"] == pytest.approx(1234.5)
    assert result["elapsed_seconds"] is None


def test_parse_kiro_uses_last_credits_match() -> None:
    text = "Credits: 2.5 • Time: 10s\nnoise\nCredits: 10.55 • Time: 3m 6s"

    result = monitor.parse_kiro_session_credits(text)

    assert result["credits"] == pytest.approx(10.55)
    assert result["elapsed_seconds"] == 186


@pytest.mark.parametrize(
    ("duration", "expected_seconds"),
    [("3m 6s", 186), ("45s", 45), ("12.5s", 12)],
)
def test_parse_kiro_duration_conversion(duration: str, expected_seconds: int) -> None:
    result = monitor.parse_kiro_session_credits(f"Credits: 1.0 • Time: {duration}")

    assert result["credits"] == pytest.approx(1.0)
    assert result["elapsed_seconds"] == expected_seconds


@pytest.mark.parametrize("text", ["", "output without a usage summary", None])
def test_parse_kiro_without_credits(text: str | None) -> None:
    assert monitor.parse_kiro_session_credits(text) == {
        "credits": 0.0,
        "elapsed_seconds": None,
    }


def test_extract_kimi_session_id_from_real_fixture() -> None:
    stdout_jsonl = (FIXTURE_DIR / "stream-json-write-file.jsonl").read_text(
        encoding="utf-8"
    )

    session_id = monitor.extract_kimi_session_id(stdout_jsonl)

    assert session_id is not None
    assert len(session_id) == 36
    assert session_id == "00000000-0000-4000-8000-000000000001"


def test_extract_kimi_session_id_fallback_and_original_value() -> None:
    stdout_jsonl = "\n".join(
        [
            json.dumps({"session_id": "first-session"}),
            "not JSON",
            json.dumps({"session_id": "  fallback-session  "}),
        ]
    )

    assert monitor.extract_kimi_session_id(stdout_jsonl) == "  fallback-session  "


def test_extract_kimi_session_id_prefers_last_resume_hint() -> None:
    stdout_jsonl = "\n".join(
        [
            json.dumps({"type": "session.resume_hint", "session_id": "resume-one"}),
            json.dumps({"type": "session.resume_hint", "session_id": "resume-two"}),
            json.dumps({"type": "other", "session_id": "later-fallback"}),
        ]
    )

    assert monitor.extract_kimi_session_id(stdout_jsonl) == "resume-two"


@pytest.mark.parametrize(
    "stdout_jsonl",
    ["", "not JSON", json.dumps({"session_id": "   "}), json.dumps(["session_id"])],
)
def test_extract_kimi_session_id_returns_none_without_match(stdout_jsonl: str) -> None:
    assert monitor.extract_kimi_session_id(stdout_jsonl) is None


def test_parse_kimi_wire_usage_matches_independent_fixture_calculation() -> None:
    wire_text = (FIXTURE_DIR / "session-write-file.jsonl").read_text(encoding="utf-8")
    sums = {
        "inputOther": 0,
        "inputCacheRead": 0,
        "inputCacheCreation": 0,
        "output": 0,
    }
    records_count = 0
    for line in wire_text.splitlines():
        obj = json.loads(line)
        if not isinstance(obj, dict) or obj.get("type") != "usage.record":
            continue
        usage = obj["usage"]
        assert isinstance(usage, dict)
        for field in sums:
            sums[field] += int(usage.get(field) or 0)
        records_count += 1

    assert records_count > 0
    result = monitor.parse_kimi_wire_usage(wire_text)

    expected_input = sums["inputOther"] + sums["inputCacheRead"] + sums["inputCacheCreation"]
    assert result == {
        "credits": pytest.approx(0.0),
        "input_tokens": expected_input,
        "input_uncached_tokens": sums["inputOther"],
        "cache_read_tokens": sums["inputCacheRead"],
        "cache_creation_tokens": sums["inputCacheCreation"],
        "output_tokens": sums["output"],
        "records_count": records_count,
    }


def test_parse_kimi_wire_usage_ignores_duplicate_loop_event_usage() -> None:
    usage = {
        "inputOther": 10,
        "inputCacheRead": 20,
        "inputCacheCreation": 30,
        "output": 4,
    }
    wire_text = "\n".join(
        [
            json.dumps({"type": "usage.record", "usage": usage}),
            json.dumps(
                {
                    "type": "context.append_loop_event",
                    "event": {"type": "step.end", "usage": usage},
                }
            ),
        ]
    )

    assert monitor.parse_kimi_wire_usage(wire_text) == {
        "credits": 0.0,
        "input_tokens": 60,
        "input_uncached_tokens": 10,
        "cache_read_tokens": 20,
        "cache_creation_tokens": 30,
        "output_tokens": 4,
        "records_count": 1,
    }


def test_parse_kimi_wire_usage_skips_invalid_records() -> None:
    valid_usage = {"inputOther": 7, "inputCacheRead": 3, "output": 2}
    invalid_usage = {"inputOther": 999, "inputCacheRead": "not-an-int", "output": 999}
    wire_text = "\n".join(
        [
            json.dumps({"type": "usage.record", "usage": "not-a-dict"}),
            json.dumps({"type": "usage.record", "usage": invalid_usage}),
            json.dumps({"type": "usage.record", "usage": valid_usage}),
        ]
    )

    assert monitor.parse_kimi_wire_usage(wire_text) == {
        "credits": 0.0,
        "input_tokens": 10,
        "input_uncached_tokens": 7,
        "cache_read_tokens": 3,
        "cache_creation_tokens": 0,
        "output_tokens": 2,
        "records_count": 1,
    }


def test_credit_threshold_is_strictly_greater_than_default() -> None:
    usage = {"credits": 5.01, "elapsed_seconds": 42}
    original_usage = copy.deepcopy(usage)

    alerts = monitor.evaluate_session_thresholds(usage, "worker", "review")

    assert usage == original_usage
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert["alert_type"] == "session_credit_exceeded"
    assert alert["severity"] == "warning"
    assert alert["role"] == "worker"
    assert alert["stage"] == "review"
    assert alert["actual"] == pytest.approx(5.01)
    assert alert["threshold"] == pytest.approx(5.0)
    assert alert["ratio"] == pytest.approx(1.0)
    assert alert["dedupe_key"] == "session_credit_exceeded:worker:review"
    assert alert["metrics"] == {
        "credits": pytest.approx(5.01),
        "elapsed_seconds": 42,
    }
    assert monitor.evaluate_session_thresholds(
        {"credits": 5.0}, "worker", "review"
    ) == []


@pytest.mark.parametrize("disabled_threshold", [0, -1, None])
def test_credit_threshold_can_be_disabled(disabled_threshold: float | None) -> None:
    thresholds = {"kiro_credits_per_session": disabled_threshold}

    alerts = monitor.evaluate_session_thresholds(
        {"credits": 100.0}, "worker", "decompose", thresholds
    )

    assert alerts == []


def test_per_role_credit_threshold_override_wins() -> None:
    thresholds = {
        "kiro_credits_per_session": 5.0,
        "per_role_overrides": {"controller": {"kiro_credits_per_session": 10.0}},
    }
    original_thresholds = copy.deepcopy(thresholds)

    assert monitor.evaluate_session_thresholds(
        {"credits": 6.0}, "controller", "decompose", thresholds
    ) == []
    other_role_alerts = monitor.evaluate_session_thresholds(
        {"credits": 6.0}, "worker", "decompose", thresholds
    )

    assert len(other_role_alerts) == 1
    assert other_role_alerts[0]["threshold"] == pytest.approx(5.0)
    assert thresholds == original_thresholds


def test_kimi_tokens_above_default_threshold_trigger_alert() -> None:
    usage = {
        "credits": 0.0,
        "elapsed_seconds": 12,
        "input_tokens": 450000,
        "input_uncached_tokens": 50000,
        "cache_read_tokens": 350000,
        "cache_creation_tokens": 50000,
        "output_tokens": 100000,
        "records_count": 2,
    }
    original_usage = copy.deepcopy(usage)

    alerts = monitor.evaluate_session_thresholds(usage, "implementer", "implement")

    assert usage == original_usage
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert["alert_type"] == "session_tokens_exceeded"
    assert alert["severity"] == "warning"
    assert alert["actual"] == 550000
    assert isinstance(alert["actual"], int)
    assert alert["threshold"] == pytest.approx(500000.0)
    assert alert["ratio"] == pytest.approx(1.1)
    assert alert["dedupe_key"] == "session_tokens_exceeded:implementer:implement"
    assert alert["metrics"] == {**usage, "credits": pytest.approx(0.0)}
    assert alert["metrics"] is not usage


def test_credit_alert_precedes_token_alert_when_both_apply() -> None:
    usage = {
        "credits": 6.0,
        "input_tokens": 500000,
        "output_tokens": 100000,
        "records_count": 1,
    }

    alerts = monitor.evaluate_session_thresholds(usage, "worker", "implement")

    assert [alert["alert_type"] for alert in alerts] == [
        "session_credit_exceeded",
        "session_tokens_exceeded",
    ]


def test_cooldown_suppresses_then_emits_after_expiry_without_mutating_state() -> None:
    candidate = {"dedupe_key": "session_credit_exceeded:worker:review", "value": 1}
    state = {candidate["dedupe_key"]: 1000.0, "unrelated": 25.0}
    original_state = copy.deepcopy(state)

    emitted, next_state = monitor.apply_cooldown([candidate], state, 2000.0)

    assert emitted == []
    assert next_state == state
    assert state == original_state

    emitted, next_state = monitor.apply_cooldown([candidate], state, 2800.0)

    assert emitted == [candidate]
    assert emitted[0] is candidate
    assert next_state[candidate["dedupe_key"]] == pytest.approx(2800.0)
    assert next_state["unrelated"] == pytest.approx(25.0)
    assert state == original_state


def test_cooldown_suppresses_duplicate_key_within_same_batch() -> None:
    first = {"dedupe_key": "duplicate", "value": 1}
    second = {"dedupe_key": "duplicate", "value": 2}

    emitted, state = monitor.apply_cooldown([first, second], None, 100.0)

    assert emitted == [first]
    assert state == {"duplicate": 100.0}


def _markdown_alerts() -> list[dict]:
    credit_alerts = monitor.evaluate_session_thresholds(
        {"credits": 6.0}, "controller", "review"
    )
    token_alerts = monitor.evaluate_session_thresholds(
        {"input_tokens": 500000, "output_tokens": 100000, "records_count": 1},
        "implementer",
        "implement",
    )
    return credit_alerts + token_alerts


def test_markdown_includes_alert_details_and_context() -> None:
    markdown = monitor.format_session_alerts_markdown(
        _markdown_alerts(),
        {"issue_number": 84, "task_id": "task-84", "repo": "aqiao/agentscompare"},
    )

    assert markdown.startswith("**Session usage alerts**")
    assert "[WARNING] session_credit_exceeded" in markdown
    assert "role `controller`" in markdown
    assert "stage `review`" in markdown
    assert "actual 6.00 / threshold 5.00" in markdown
    assert "role `implementer`" in markdown
    assert "stage `implement`" in markdown
    assert "actual 600000 / threshold 500000" in markdown
    assert "Issue #84" in markdown
    assert "task `task-84`" in markdown
    assert "repo `aqiao/agentscompare`" in markdown
    assert monitor.format_session_alerts_markdown([]) == ""


def test_markdown_truncates_200_alerts_to_maximum_length() -> None:
    alert = _markdown_alerts()[0]

    markdown = monitor.format_session_alerts_markdown([alert] * 200)

    assert len(markdown) <= 3500
    assert markdown.endswith("\n…(truncated)")


def test_markdown_redacts_sensitive_token_in_context() -> None:
    sensitive_token = "ghp_" + "a1" * 10

    markdown = monitor.format_session_alerts_markdown(
        _markdown_alerts()[:1], {"task_id": sensitive_token}
    )

    assert "<REDACTED>" in markdown
    assert sensitive_token not in markdown
